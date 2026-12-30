"""Tests for the real coordinator rotation copy.

The fixtures are intentionally small, local, and created in each test so the
rehearsal never reads the live flight directory.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from scripts.flight.render_latido import render_handoff_template


MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "flight"
    / "rotate_coordinator_real.py"
)
MOTOR_ROOT = Path(__file__).resolve().parents[2]
FILES = ("flight_roster.json", "session_registry.json", "roster_changes.jsonl")
OUT_THREAD = "mcp:faa4a4cd-6d32-4bb1-a936-ee99a5925c39"
OUT_CODE = "CO-10"
IN_THREAD = "mcp:00000000-0000-0000-0000-00000000c011"
IN_CODE = "CO-11"
REAL_IN_THREAD = "mcp:incoming-real"


def _load_module():
    """Load the delivered module through importlib.

    Before: the delivered module exists at MODULE_PATH.
    During: creates an importlib module specification and executes it.
    After: returns the loaded module object.
    """
    spec = importlib.util.spec_from_file_location(
        "rotate_coordinator_real", MODULE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_json(path: Path, data: object) -> None:
    """Write a canonical UTF-8 JSON fixture.

    Before: path is inside a temporary fixture directory.
    During: serializes data with the formatting required by the rotator.
    After: writes one final newline and no carriage returns.
    """
    path.write_bytes(
        (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    )


def _create_user_approval_store(path: Path) -> None:
    """Create the measured SQLite projection used by approved-by tests.

    Before: path points inside an isolated pytest temporary directory.
    During: create the real projection tables and one user plus one assistant row.
    After: leave a readable store for the rotator's read-only user-msg validator.
    """
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT,
                thread_id TEXT,
                created_at TEXT,
                updated_at TEXT,
                streaming INTEGER,
                payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT,
                created_at TEXT,
                updated_at TEXT,
                deleted_at TEXT
            );
            """
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
            (
                "mcp:approval-thread",
                "2026-11-27T10:00:00.000Z",
                "2026-11-27T10:00:00.000Z",
                None,
            ),
        )
        connection.executemany(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    "11111111-2222-3333-4444-555555555555",
                    "mcp:approval-thread",
                    "2026-11-27T10:01:00.001Z",
                    "2026-11-27T10:01:00.001Z",
                    0,
                    json.dumps(
                        {
                            "createdBy": "user",
                            "creationSource": "web",
                            "text": "orden de usuario",
                        }
                    ),
                ),
                (
                    "22222222-2222-2222-2222-222222222222",
                    "mcp:approval-thread",
                    "2026-11-27T10:02:00.001Z",
                    "2026-11-27T10:02:00.001Z",
                    0,
                    json.dumps(
                        {
                            "createdBy": "assistant",
                            "creationSource": "web",
                            "text": "respuesta",
                        }
                    ),
                ),
            ],
        )
        connection.commit()
    finally:
        connection.close()


def _init_fixture_git(path: Path) -> None:
    """Give a coordination fixture its own git-common-dir."""
    result = subprocess.run(
        ["git", "init"], cwd=path, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def _init_fixture_git_worktrees(tmp_path: Path) -> tuple[Path, Path]:
    """Create two temporary worktrees sharing one toy git-common-dir.

    Before: tmp_path is a pytest-owned temporary directory.
    During: initializes one repository, creates an empty commit, and adds a
        detached second worktree.
    After: returns two distinct worktree roots backed by the same git-common-dir.
    """
    phase_root = tmp_path / "phase-worktree"
    runner_root = tmp_path / "runner-worktree"
    phase_root.mkdir()
    initialized = subprocess.run(
        ["git", "init"], cwd=phase_root, capture_output=True, text=True, check=False
    )
    assert initialized.returncode == 0, initialized.stderr
    committed = subprocess.run(
        [
            "git",
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        cwd=phase_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert committed.returncode == 0, committed.stderr
    added = subprocess.run(
        ["git", "worktree", "add", "--detach", str(runner_root), "HEAD"],
        cwd=phase_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert added.returncode == 0, added.stderr
    return phase_root, runner_root


def _write_suite_lock(module, fl_dir: Path, *, level: str | None = "all") -> Path:
    """Write a live synthetic suite lock under the fixture's own git dir."""
    paths = module._coordination.resolve_coordination_paths(fl_dir)
    lock_file = paths.cross_worktree_lock
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "started_at": "2026-12-01T10:00:00+00:00",
        "cwd": str(fl_dir),
        "worktree": str(fl_dir / "other-worktree"),
    }
    if level is not None:
        payload["level"] = level
    lock_file.write_text(json.dumps(payload), encoding="utf-8")
    return lock_file


def _make_fixtures(
    tmp_path: Path,
    *,
    omit_supervisor: bool = False,
    supervisor_override: dict | str | None = None,
) -> Path:
    """Create minimal valid roster, registry, and change-log fixtures.

    Before: tmp_path is an isolated pytest temporary directory.
    During: builds distinct outgoing/incoming identities and matching registry data.
    After: returns a flight-directory path suitable for --fl-dir.
    """
    fl_dir = tmp_path / "fixtures"
    fl_dir.mkdir()
    out_thread = OUT_THREAD
    in_thread = IN_THREAD
    supervisor_thread = "mcp:supervisor-thread"
    active_roles = {
        "orquestador": {
            "threadId": out_thread,
            "session_code": OUT_CODE,
            "since": "2026-10-28T10:00:00+00:00",
            "set_by": "fixture",
            "predecessor_threadId": supervisor_thread,
            "version": 1,
            "status": "active",
            "approved_by": "fixture",
            "estado": "ACTIVO",
        }
    }
    if not omit_supervisor:
        active_roles["supervisor"] = (
            supervisor_override
            if supervisor_override is not None
            else {
                "threadId": supervisor_thread,
                "session_code": "SUP-1",
                "since": "2026-10-28T10:00:00+00:00",
                "set_by": "fixture",
                "predecessor_threadId": None,
                "version": 1,
                "status": "active",
                "approved_by": "fixture",
            }
        )
    _write_json(
        fl_dir / "flight_roster.json",
        {
            "active_roles": active_roles,
            "cadena_contexto": [],
        },
    )
    _write_json(
        fl_dir / "session_registry.json",
        {
            "autoridad": {"owner": "fixture"},
            "orquestador_activo": OUT_CODE,
            "cadena_consulta": {
                "desde_orquestador": [],
                "latidos_en_cascada": "fixture",
            },
            "sessions": [
                {
                    "code": OUT_CODE,
                    "role": "orquestadora",
                    "slot": "coordinadora-10",
                    "threadId": out_thread,
                    "started": "2026-10-28T10:00:00+00:00",
                    "status": "ACTIVA",
                },
                {
                    "code": "SUP-1",
                    "role": "supervisora",
                    "slot": "supervisora-1",
                    "threadId": supervisor_thread,
                    "started": "2026-10-28T10:00:00+00:00",
                    "status": "ACTIVA",
                },
                {
                    "code": IN_CODE,
                    "role": "orquestadora",
                    "slot": "coordinadora-11",
                    "threadId": in_thread,
                    "started": "2026-10-28T10:00:00+00:00",
                    "status": "PENDIENTE_ACK",
                },
            ],
        },
    )
    (fl_dir / "roster_changes.jsonl").write_text("", encoding="utf-8")
    design_dir = fl_dir / "diseno"
    design_dir.mkdir()
    (design_dir / "fixture.md").write_text("# Fixture order\n", encoding="utf-8")
    return fl_dir


def _make_relevo_fixtures(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a real startup, signed-state, and handoff package.

    Before: ``tmp_path`` is an isolated pytest directory.
    During: materialize every double-brace startup marker and emit the signed
        state through the production signer with all identity fields explicit.
    After: return the flight directory, startup file, and handoff file.
    """
    fl_dir = _make_fixtures(tmp_path)
    registry_path = fl_dir / "session_registry.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    for session in registry["sessions"]:
        if session["code"] == IN_CODE:
            session["threadId"] = REAL_IN_THREAD
    _write_json(registry_path, registry)

    design_dir = fl_dir / "diseno"
    design_dir.mkdir(exist_ok=True)
    manifest_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    manifest = design_dir / f"MANIFIESTO_ARRANQUE_ROLES_{manifest_date}.md"
    manifest.write_text("# Fixture manifest\n", encoding="utf-8", newline="\n")
    template = (
        MOTOR_ROOT / "prompts" / "vuelo_pilares_templates" / "ARRANQUE_PLANTILLA.md"
    ).read_text(encoding="utf-8")
    values = {
        "ID_PROPIO": IN_CODE,
        "ROL": "coordinadora",
        "VUELO_ID": "vuelo-fixture",
        "HILO_PROPIO": REAL_IN_THREAD,
        "ID_SUPERVISORA": "CO-9",
        "HILO_SUPERVISORA": "mcp:supervisor-thread",
        "ID_COORDINADORA": IN_CODE,
        "HILO_COORDINADORA": REAL_IN_THREAD,
        "CASCADA_CONTEXTO": "ninguna",
        "MOTOR_ROOT": str(MOTOR_ROOT).replace("\\", "/"),
        "FLIGHT_DIR": str(fl_dir).replace("\\", "/"),
        "OPS_DIR": str(tmp_path / "ops").replace("\\", "/"),
        "PYTHON": str(Path(sys.executable)).replace("\\", "/"),
        "CADENCIA_MIN": "5",
        "COMANDO_CUPO_OPCIONAL": "NO MEDIDO",
        "HEAD_SHA": "1c213a9a5018cc7bdcea160d24925f573494e541",
        "RAMA_VUELO": "implantador/232k-20261213",
        "OBJETIVO_TEXTO": "validar el relevo de coordinadora",
        "GO_MENSAJE_ID": "fixture-go",
        "CONSULT_MODE": "off",
        "MANIFEST_PATH": str(manifest).replace("\\", "/"),
        "MANIFEST_SHA256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
    }
    for marker, value in values.items():
        template = template.replace("{{" + marker + "}}", value)
    assert "{{" not in template
    package = design_dir / "ARRANQUE_fixture.md"
    package.write_text(template, encoding="utf-8", newline="\n")

    state = design_dir / "ESTADO_RELEVO_VIGENTE.json"
    signer = MOTOR_ROOT / "scripts" / "flight" / "sign_relevo_state.py"
    command = f'"{sys.executable}" "{signer}" --selfcheck'
    emitted = subprocess.run(
        [
            sys.executable,
            str(signer),
            "--emit",
            "--out",
            str(state),
            "--rol",
            "coordinadora",
            "--hilo",
            REAL_IN_THREAD,
            "--runtime-mode",
            "engine-dev",
            "--delivery-authority",
            "fixture-authority",
            "--mensaje-id",
            "fixture-message",
            "--comando",
            command,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert emitted.returncode == 0, emitted.stdout + emitted.stderr
    handoff = design_dir / "HANDOFF_fixture.md"
    handoff_rc, handoff_text = render_handoff_template(
        fl_dir, IN_CODE, MOTOR_ROOT, sys.executable
    )
    assert handoff_rc == 0
    handoff.write_text(handoff_text, encoding="utf-8", newline="")
    return fl_dir, package, handoff


def _run_cli(
    *args: str, inject_defaults: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run the delivered module as a real subprocess.

    Before: args contains a CLI invocation after the module path.
    During: injects omitted identity and authority defaults when requested,
        then executes the module with the current test interpreter.
    After: returns captured stdout, stderr, and the literal process return code.
    """
    cli_args = list(args)
    if inject_defaults:
        identity_defaults = (
            ("--out-code", OUT_CODE),
            ("--out-thread", OUT_THREAD),
            ("--in-code", IN_CODE),
            ("--in-thread", IN_THREAD),
            ("--slot", "coordinadora-11"),
            ("--package", "diseno/ARRANQUE_CO-11_20261030.md"),
            ("--actor", "SUP-1"),
        )
        for flag, value in identity_defaults:
            if flag not in cli_args:
                cli_args.extend([flag, value])
        if "--actor-thread" not in cli_args:
            cli_args.extend(["--actor-thread", "mcp:supervisor-thread"])
        if "--approved-by" not in cli_args:
            cli_args.extend(["--approved-by", "order:fixture#anchor"])
    return subprocess.run(
        [sys.executable, str(MODULE_PATH), *cli_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _make_phase_a_args(**overrides: object):
    """Build a minimal phase_a argument object with override support.

    Before: overrides supplies any field that must differ from the default.
    During: merges overrides onto the default identity/metadata fields phase_a reads.
    After: returns a lightweight object exposing those fields as attributes.
    """
    base = {
        "out_thread": OUT_THREAD,
        "out_code": OUT_CODE,
        "in_thread": IN_THREAD,
        "in_code": IN_CODE,
        "ack_receipt": None,
        "slot": "coordinadora-11",
        "package": "fixture",
        "approved_by": "fixture",
        "reason": "test",
        "actor_thread": "mcp:supervisor-thread",
    }
    base.update(overrides)
    if "actor_thread" not in overrides and overrides.get("out_thread") == IN_THREAD:
        # A completed relay promotes the previous outgoing coordinator to the
        # supervisor role.  The immutable rollback tests import this helper and
        # use ``out_thread=IN_THREAD`` for their second relay.
        base["actor_thread"] = OUT_THREAD
    return type("Args", (), base)()


def test_activation_prints_reset_rebind_recipe_without_t3_call() -> None:
    """WOT-2026-394b: rebind output delegates scheduling to the T3 operator."""

    module = _load_module()
    recipe = module.reset_rebind_recipe(
        MOTOR_ROOT,
        scheduled_task_id="reset-co-11",
        thread_id=IN_THREAD,
        account="CO-11",
        cache="cache.json",
    )
    assert "scheduledTaskId=reset-co-11" in recipe
    assert f"bindToCurrentThread={IN_THREAD}" in recipe
    assert "runAt=<runAt_utc>" in recipe
    assert "boundThreadId=" in recipe
    assert "enabled=true" in recipe
    assert "nextRunAt=<runAt_utc>" in recipe
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "schedule_task" not in source


def test_main_rehearsal_prints_reset_rebind_recipe(tmp_path: Path) -> None:
    """WOT-2026-394b a-04: main imprime la receta por su camino real."""

    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--out-code",
        OUT_CODE,
        "--out-thread",
        OUT_THREAD,
        "--in-code",
        IN_CODE,
        "--in-thread",
        IN_THREAD,
        "--rehearsal",
        "--reset-account",
        IN_CODE,
        "--reset-cache",
        "cache.json",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "RECETA RESET REBIND (T3, ejecutar fuera de Python):" in result.stdout
    assert f"bindToCurrentThread={IN_THREAD}" in result.stdout
    assert "runAt=<runAt_utc>" in result.stdout
    assert "boundThreadId=" in result.stdout
    assert "enabled=true" in result.stdout
    assert "nextRunAt=<runAt_utc>" in result.stdout


def _load_writer():
    """Load flight_roster_writer.py once per session, cached by real module name.

    Before: scripts/flight_roster_writer.py exists at MOTOR_ROOT/scripts.
    During: reuses sys.modules["flight_roster_writer"] if a previous test already loaded it,
        otherwise loads it fresh via importlib and registers it under that name so monkeypatch
        can target its attributes by object reference across this test module.
    After: returns the (possibly cached) module object.
    """
    if "flight_roster_writer" in sys.modules:
        return sys.modules["flight_roster_writer"]
    writer_path = MOTOR_ROOT / "scripts" / "flight_roster_writer.py"
    spec = importlib.util.spec_from_file_location("flight_roster_writer", writer_path)
    assert spec is not None and spec.loader is not None
    writer = importlib.util.module_from_spec(spec)
    sys.modules["flight_roster_writer"] = writer
    spec.loader.exec_module(writer)
    return writer


def _load_module_under_test():
    """Load the module under phase-a test, honoring WOT_194B_MODULE_UNDER_TEST.

    Before: WOT_194B_MODULE_UNDER_TEST may point at an alternate module (e.g. a BASE copy).
    During: loads that path, or MODULE_PATH by default, via importlib, then wires its W alias
        to the (possibly mutant-patched) writer from _load_writer().
    After: returns the loaded module with module.W already set.
    """
    path = Path(os.environ.get("WOT_194B_MODULE_UNDER_TEST", str(MODULE_PATH)))
    spec = importlib.util.spec_from_file_location(
        "rotate_coordinator_real_under_test", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.W = _load_writer()
    return module


@pytest.fixture(autouse=True)
def _wot_194b_mutant(monkeypatch: pytest.MonkeyPatch):
    """Apply the m-01/m-02 WOT_194B_MUTANT patch, if any, before the test body runs.

    Before: WOT_194B_MUTANT may select one row of the m-01/m-02 mutant table.
    During: with no variable set, this is a no-op; otherwise it monkeypatches the cached
        flight_roster_writer module so phase_a observes the mutated behaviour.
    After: monkeypatch reverts the patch automatically at test teardown.
    """
    mutant = os.environ.get("WOT_194B_MUTANT")
    if mutant is None:
        yield
        return
    writer = _load_writer()
    if mutant == "m01_ancestro_noop":
        monkeypatch.setattr(writer, "write_ancestro_directo", lambda *a, **k: None)
    elif mutant == "m01_identidad_saliente":
        real = writer.write_ancestro_directo

        def _wrong_identity(
            roster_path,
            *,
            thread_id,
            session_code,
            changes_log_path,
            actor,
            reason,
        ):
            return real(
                roster_path,
                thread_id=OUT_THREAD,
                session_code=OUT_CODE,
                changes_log_path=changes_log_path,
                actor=actor,
                reason=reason,
            )

        monkeypatch.setattr(writer, "write_ancestro_directo", _wrong_identity)
    elif mutant == "m02_supervisora_valida":
        real_read = writer._read_roster

        def _forced_valid_supervisor(path):
            data = real_read(path)
            data["active_roles"]["supervisor"] = {
                "threadId": "mcp:supervisor-thread",
                "session_code": "SUP-1",
            }
            return data

        monkeypatch.setattr(writer, "_read_roster", _forced_valid_supervisor)
    yield


def test_rotate_coordinator_real_fases_iguales_al_original() -> None:
    """Verify that the copied module still exposes phase A before phase B."""
    module = _load_module()
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert source.index("def phase_a") < source.index("def phase_b")
    assert callable(module.phase_a)
    assert callable(module.phase_b)
    assert callable(module.guard)


def _146z_row(code, role, message_id, **changes):
    """Build a complete marked IM/TR supervisor-post row for WOT-2026-146z.

    Before: ``code``, ``role``, and ``message_id`` identify one synthetic row.
    During: compose the stable registry fields and apply explicit test changes.
    After: return one isolated row whose supervisor order and note marker are
        suitable for the real post selector.
    """
    row = {
        "code": code,
        "role": role,
        "threadId": f"mcp:{code.lower()}-thread",
        "started": "2026-12-27T10:00:00+00:00",
        "status": "ACTIVA",
        "reporta_a": "SUP-1",
        "nota": f"nota {code} | puesto_supervisora:SUP-1 | fin",
        "celda_asignacion": {
            "orden": {"messageId": message_id},
        },
        "campo_extra": f"extra-{code}",
    }
    row.update(changes)
    return row


def test_146z_m01_mueve_tr_e_im_y_conserva_la_nota_entera(tmp_path: Path) -> None:
    """M-01: phase A moves three live post rows and preserves every other field.

    Before: the isolated registry contains a TR, a paused IM, and a TR whose
        parent is SUP-1's thread, all in SUP-1's marked post.
    During: execute phase A through the existing 586c fixture helper.
    After: both complete rows equal their hand-written expected copies.
    """
    module, fl, backups = _world_586c(tmp_path)
    tr = _146z_row(
        "TR-146Z-1",
        "triaje",
        "11111111-2222-3333-4444-555555555555",
        nota="alta del TR | puesto_supervisora:SUP-10 |  puesto_supervisora:SUP-1 |  puesto_supervisora:SUP |fin  ",
    )
    im = _146z_row(
        "IM-146Z-1",
        "implantacion",
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        status="PAUSADA",
        nota=" IM |  puesto_supervisora:SUP-1  | otro |",
    )
    tr_thread_parent = _146z_row(
        "TR-146Z-THREAD",
        "triaje",
        "bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
        reporta_a="mcp:supervisor-thread",
        nota="x | puesto_supervisora:mcp:supervisor-thread | y",
    )
    _edit_registry_586c(
        fl, lambda data: data["sessions"].extend([tr, im, tr_thread_parent])
    )
    expected_tr = tr.copy()
    expected_tr["reporta_a"] = OUT_CODE
    expected_tr["nota"] = (
        "alta del TR | puesto_supervisora:SUP-10 |  puesto_supervisora:CO-10 |  puesto_supervisora:SUP |fin  "
    )
    expected_im = im.copy()
    expected_im["reporta_a"] = OUT_CODE
    expected_im["nota"] = " IM |  puesto_supervisora:CO-10  | otro |"
    expected_thread = tr_thread_parent.copy()
    expected_thread["reporta_a"] = OUT_CODE
    expected_thread["nota"] = "x | puesto_supervisora:CO-10 | y"

    _run_a_586c(module, fl, backups)
    registry = json.loads((fl / "session_registry.json").read_text(encoding="utf-8"))
    actual = {row["code"]: row for row in registry["sessions"]}
    assert actual[tr["code"]] == expected_tr
    assert actual[im["code"]] == expected_im
    assert actual[tr_thread_parent["code"]] == expected_thread


def test_146z_m02_descarta_casos_no_elegibles_y_mueve_el_control(
    tmp_path: Path,
) -> None:
    """M-02: only the marked live rows whose parent is SUP-1 move.

    Before: the registry has six exclusion cases and one valid control row.
    During: run phase A using the real selector and registry writer.
    After: every exclusion row is byte-equivalent in content and the control
        row alone points to CO-10.
    """
    module, fl, backups = _world_586c(tmp_path)
    rows = [
        _146z_row(
            "IM-146Z-NOMARK",
            "implantacion",
            "00000000-0000-0000-0000-000000000001",
            nota="sin marca",
        ),
        _146z_row(
            "IM-146Z-OTHER",
            "implantacion",
            "00000000-0000-0000-0000-000000000002",
            nota="puesto_supervisora:CO-9",
        ),
        _146z_row("IM-146Z-BADUUID", "implantacion", "bad"),
        _146z_row(
            "TR-146Z-DONE",
            "triaje",
            "00000000-0000-0000-0000-000000000003",
            status="ENTREGADA",
        ),
        _146z_row(
            "IM-146Z-SUP0",
            "implantacion",
            "00000000-0000-0000-0000-000000000004",
            reporta_a="SUP-0",
            nota="puesto_supervisora:SUP-0",
        ),
        _146z_row(
            "IM-146Z-OUT",
            "implantacion",
            "00000000-0000-0000-0000-000000000005",
            reporta_a=OUT_CODE,
            nota=f"puesto_supervisora:{OUT_CODE}",
        ),
        _146z_row("TR-146Z-CONTROL", "triaje", "00000000-0000-0000-0000-000000000006"),
    ]
    sup0 = {
        "code": "SUP-0",
        "role": "supervisora",
        "threadId": "mcp:supervisor-0",
        "started": "2026-12-27T10:00:00+00:00",
        "status": "ACTIVA",
    }
    before = {row["code"]: row.copy() for row in rows}
    _edit_registry_586c(fl, lambda data: data["sessions"].extend([sup0, *rows]))
    full_registry = json.loads(
        (fl / "session_registry.json").read_text(encoding="utf-8")
    )
    identity_before = module._supervisora_identity(full_registry["sessions"])
    assert module._is_supervisora_puesto(rows[4], identity_before) is True
    assert module._is_supervisora_puesto(rows[3], identity_before) is True
    _run_a_586c(module, fl, backups)
    registry = json.loads((fl / "session_registry.json").read_text(encoding="utf-8"))
    actual = {row["code"]: row for row in registry["sessions"]}
    for code, expected in before.items():
        expected = expected.copy()
        if code == "TR-146Z-CONTROL":
            expected["reporta_a"] = OUT_CODE
            expected["nota"] = "nota TR-146Z-CONTROL | puesto_supervisora:CO-10 | fin"
        assert actual[code] == expected


def test_146z_m03_mantiene_la_conformidad_en_ambos_controles(
    tmp_path: Path, monkeypatch
) -> None:
    """M-03: moved rows remain valid supervisor-post rows to both checkers.

    Before: an isolated fixture contains one marked IM and one marked TR.
    During: phase A moves both and the two checker modules are loaded by path.
    After: both imported selectors accept both rows and their parent is CO-10.
    """
    module, fl, backups = _world_586c(tmp_path)
    rows = [
        _146z_row("IM-146Z-03", "implantacion", "00000000-0000-0000-0000-000000000011"),
        _146z_row("TR-146Z-03", "triaje", "00000000-0000-0000-0000-000000000012"),
    ]
    _edit_registry_586c(fl, lambda data: data["sessions"].extend(rows))
    _run_a_586c(module, fl, backups)
    registry = json.loads((fl / "session_registry.json").read_text(encoding="utf-8"))
    post = importlib.util.spec_from_file_location(
        "post_146z", MOTOR_ROOT / "scripts/flight/post_relevo_check.py"
    )
    stall = importlib.util.spec_from_file_location(
        "stall_146z", MOTOR_ROOT / "scripts/flight/flight_stall_check.py"
    )
    assert post is not None and post.loader is not None
    assert stall is not None and stall.loader is not None
    post_module = importlib.util.module_from_spec(post)
    stall_module = importlib.util.module_from_spec(stall)
    monkeypatch.setitem(sys.modules, post.name, post_module)
    monkeypatch.setitem(sys.modules, stall.name, stall_module)
    post.loader.exec_module(post_module)
    stall.loader.exec_module(stall_module)
    identity = post_module._supervisora_identity(registry["sessions"])
    stall_identity = stall_module._supervisora_identity(registry["sessions"])
    for row in rows:
        actual = next(
            item for item in registry["sessions"] if item["code"] == row["code"]
        )
        assert actual["reporta_a"] == OUT_CODE
        assert post_module._is_supervisora_puesto(actual, identity) is True
        assert stall_module._is_supervisora_puesto(actual, stall_identity) is True


def test_146z_m11_mueve_tr_del_puesto_y_no_im_de_la_saliente(tmp_path: Path) -> None:
    """M-11: the real mixed case moves three TR rows and no ordinary IM rows.

    Before: three TR rows belong to SUP-1 and two IM rows belong to CO-10.
    During: run phase A on the isolated fixture.
    After: only the three marked TR parents change to CO-10.
    """
    module, fl, backups = _world_586c(tmp_path)
    rows = [
        _146z_row(
            f"TR-146Z-11-{index}",
            "triaje",
            f"00000000-0000-0000-0000-00000000004{index}",
        )
        for index in range(1, 4)
    ]
    rows.extend(
        _146z_row(
            f"IM-146Z-11-{index}",
            "implantacion",
            f"00000000-0000-0000-0000-00000000005{index}",
            reporta_a=OUT_CODE,
            nota="IM corriente",
        )
        for index in range(1, 3)
    )
    expected_im_rows = [row.copy() for row in rows[3:]]
    _edit_registry_586c(fl, lambda data: data["sessions"].extend(rows))
    _run_a_586c(module, fl, backups)
    registry = json.loads((fl / "session_registry.json").read_text(encoding="utf-8"))
    actual = {row["code"]: row for row in registry["sessions"]}
    assert [actual[row["code"]]["reporta_a"] for row in rows[:3]] == [OUT_CODE] * 3
    assert [actual[row["code"]]["reporta_a"] for row in rows[3:]] == [OUT_CODE] * 2
    assert [actual[row["code"]]["nota"] for row in rows[3:]] == ["IM corriente"] * 2
    assert [actual[row["code"]] for row in rows[3:]] == expected_im_rows
    assert actual[rows[0]["code"]]["nota"] == (
        "nota TR-146Z-11-1 | puesto_supervisora:CO-10 | fin"
    )
    assert actual[rows[1]["code"]]["nota"] == (
        "nota TR-146Z-11-2 | puesto_supervisora:CO-10 | fin"
    )
    assert actual[rows[2]["code"]]["nota"] == (
        "nota TR-146Z-11-3 | puesto_supervisora:CO-10 | fin"
    )


def test_146z_m04a_reloj_y_rastro_secuencial_exactos(
    tmp_path: Path, monkeypatch
) -> None:
    """M-04a: a changing clock still yields one exact transfer record.

    Before: two marked post rows exist in an isolated fixture.
    During: replace now with a one-second clock and observe the disk journal at
        the transfer append.
    After: the event has exactly five keys, A_DONE is already durable, and its
        detail is the hand-written contract string.
    """
    module, fl, backups = _world_586c(tmp_path)
    rows = [
        _146z_row("TR-146Z-04A", "triaje", "00000000-0000-0000-0000-000000000091"),
        _146z_row(
            "IM-146Z-04A", "implantacion", "00000000-0000-0000-0000-000000000092"
        ),
    ]
    _edit_registry_586c(fl, lambda data: data["sessions"].extend(rows))
    clock = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    ticks = {"count": 0}

    def ticking_now():
        value = clock + timedelta(seconds=ticks["count"])
        ticks["count"] += 1
        return value.isoformat(timespec="seconds")

    monkeypatch.setattr(module, "now", ticking_now)
    real_append = module.W._append_change_line
    observed = {}

    def observe_append(path, **kwargs):
        if kwargs.get("change") == "traspaso_puesto_supervisora":
            journal = module._read_journal(fl)
            observed.update(state=journal["state"], relevo_id=journal["relevo_id"])
        return real_append(path, **kwargs)

    monkeypatch.setattr(module.W, "_append_change_line", observe_append)
    _run_a_586c(module, fl, backups)
    events = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    transfers = [
        event for event in events if event["change"] == "traspaso_puesto_supervisora"
    ]
    assert len(transfers) == 1
    transfer = transfers[0]
    journal = json.loads((fl / "relevo_journal.json").read_text(encoding="utf-8"))
    assert set(transfer) == {"ts", "by", "change", "detail", "reason"}
    assert transfer["by"] == "SUP-1"
    assert transfer["change"] == "traspaso_puesto_supervisora"
    assert transfer["reason"] == "test"
    assert transfer["detail"] == (
        f"relevo_id={journal['relevo_id']}; old_supervisora=SUP-1; "
        "new_supervisora=CO-10; incoming_coordinator=CO-11; "
        "codes=TR-146Z-04A,IM-146Z-04A; "
        "message_ids=00000000-0000-0000-0000-000000000091,"
        "00000000-0000-0000-0000-000000000092"
    )
    assert observed == {"state": "A_DONE", "relevo_id": journal["relevo_id"]}


def test_146z_m04b_sin_filas_del_puesto_no_hay_rastro(tmp_path: Path) -> None:
    """M-04b: an ordinary CO-10 IM creates no supervisor-post transfer line.

    Before: the isolated registry contains one unmarked IM owned by CO-10.
    During: run phase A through the normal fixture path.
    After: the journal is A_DONE and no transfer change exists.
    """
    module, fl, backups = _world_586c(tmp_path)
    row = _146z_row(
        "IM-146Z-04B",
        "implantacion",
        "00000000-0000-0000-0000-000000000093",
        reporta_a=OUT_CODE,
        nota="IM corriente",
    )
    _edit_registry_586c(fl, lambda data: data["sessions"].append(row))
    _run_a_586c(module, fl, backups)
    journal = json.loads((fl / "relevo_journal.json").read_text(encoding="utf-8"))
    events = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert journal["state"] == "A_DONE"
    assert not any(event["change"] == "traspaso_puesto_supervisora" for event in events)


def test_146z_m05_error_original_y_registro_previamente_movido(
    tmp_path: Path, monkeypatch
) -> None:
    """M-05: the original append error observes the already-written move.

    Before: one marked post row exists and all tracked bytes are captured.
    During: write the real transfer line, record disk state, then raise one
        saved error object.
    After: pytest sees that same object, disk had CO-10 at failure time, and
        phase-A restoration returns all tracked bytes.
    """
    module, fl, backups = _world_586c(tmp_path)
    row = _146z_row("TR-146Z-05B", "triaje", "00000000-0000-0000-0000-000000000094")
    _edit_registry_586c(fl, lambda data: data["sessions"].append(row))
    before = _state_586c(fl)
    real_append = module.W._append_change_line
    error = RuntimeError("saved transfer failure")
    observed = {}

    def append_then_fail(path, **kwargs):
        result = real_append(path, **kwargs)
        if kwargs.get("change") == "traspaso_puesto_supervisora":
            registry = json.loads(
                (fl / "session_registry.json").read_text(encoding="utf-8")
            )
            observed["reporta_a"] = next(
                item for item in registry["sessions"] if item["code"] == row["code"]
            )["reporta_a"]
            raise error
        return result

    monkeypatch.setattr(module.W, "_append_change_line", append_then_fail)
    with pytest.raises(RuntimeError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert observed["reporta_a"] == OUT_CODE
    assert _state_586c(fl) == before


def test_argumentos_rutas_motor_fl_backups(tmp_path: Path) -> None:
    """Verify route arguments, validation codes, and the positive rehearsal path."""
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    valid = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--rehearsal",
    )
    assert valid.returncode == 0, valid.stdout + valid.stderr

    missing = tmp_path / "NOEXISTE"
    invalid = _run_cli(
        "--motor-root",
        str(missing),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--rehearsal",
    )
    assert invalid.returncode == 3
    assert str(missing) in invalid.stdout + invalid.stderr

    no_fl = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--backups-dir",
        str(backups_dir),
        "--rehearsal",
    )
    assert no_fl.returncode == 2

    no_backups = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--rehearsal",
    )
    assert no_backups.returncode == 2

    inert_root = tmp_path / "existing-but-incomplete"
    inert_root.mkdir()
    inert = _run_cli(
        "--motor-root",
        str(inert_root),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--rehearsal",
    )
    assert inert.returncode not in (0, 2, 3)


def test_rehearsal_con_control_negativo(tmp_path: Path) -> None:
    """Verify the negative guard control and real-file immutability output."""
    fl_dir = _make_fixtures(tmp_path)
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--rehearsal",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "CONTROL NEGATIVO" in output and "rc 1" in output
    assert "FICHEROS REALES INTACTOS: True" in output


def test_literal_timestamp_falso_ausente() -> None:
    """Verify that the copied module contains no stale literal timestamp."""
    assert MODULE_PATH.read_text(encoding="utf-8").count("a las 13:59") == 0


def test_phase_b_writes_post_rotation_deadline(tmp_path: Path) -> None:
    """Phase B records the active timestamp and seven-minute deadline.

    Before: a valid phase-B fixture has an incoming registry session.
    During: execute phase_b with the existing roster writer.
    After: the incoming session contains parseable active and deadline fields.
    """
    module = _load_module()
    fl_dir = _make_fixtures(tmp_path)
    writer_path = MOTOR_ROOT / "scripts" / "flight_roster_writer.py"
    spec = importlib.util.spec_from_file_location("flight_roster_writer", writer_path)
    assert spec is not None and spec.loader is not None
    writer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(writer)
    module.W = writer
    args = _make_phase_a_args(reason="test")
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    module.phase_a(fl_dir, args, backups_dir, "TEST")
    journal = module._read_journal(fl_dir)
    receipt_path = fl_dir / "diseno" / "RECIBO_ACK_CO-11.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(
        receipt_path,
        {
            "relevo_id": journal["relevo_id"],
            "out_code": args.out_code,
            "out_thread": args.out_thread,
            "in_code": args.in_code,
            "in_thread": args.in_thread,
            "ack_ts": journal["phase_a_ts"],
            "nonce": "legacy-deadline-test",
            "by": "SUP-1",
            "actor_thread": journal["actor_thread"],
            "actor_code": journal["actor_code"],
        },
    )
    args.ack_receipt = str(receipt_path)

    module.phase_b(fl_dir, args, "TEST")

    data = json.loads((fl_dir / "session_registry.json").read_text(encoding="utf-8"))
    incoming = next(item for item in data["sessions"] if item["code"] == "CO-11")
    active = module.datetime.datetime.fromisoformat(incoming["activo_ts"])
    deadline = module.datetime.datetime.fromisoformat(incoming["post_relevo_plazo"])
    assert deadline - active == module.datetime.timedelta(minutes=7)


def test_phase_a_escribe_ancestro_directo_con_la_supervisora_previa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """phase_a writes active_roles.ancestro_directo with the previous supervisor's identity.

    Before: a valid fixture has a distinct outgoing orchestrator, incoming orchestrator, and
        supervisor; W.write_ancestro_directo/W.write_supervisor are instrumented to record order.
    During: phase_a runs once against the fixture.
    After: ancestro_directo matches the previous supervisor (never the outgoing orchestrator),
        the write happened exactly once and strictly before write_supervisor, and the change
        log recorded it.
    """
    module = _load_module_under_test()
    assert module.RotationRejectedError
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()

    order: list[str] = []
    real_ancestro = module.W.write_ancestro_directo
    real_supervisor = module.W.write_supervisor

    def _ancestro(*args, **kwargs):
        order.append("ancestro_directo")
        return real_ancestro(*args, **kwargs)

    def _supervisor(*args, **kwargs):
        order.append("write_supervisor")
        return real_supervisor(*args, **kwargs)

    monkeypatch.setattr(module.W, "write_ancestro_directo", _ancestro)
    monkeypatch.setattr(module.W, "write_supervisor", _supervisor)

    args = _make_phase_a_args()
    module.phase_a(fl_dir, args, backups_dir, "TEST")

    roster = json.loads((fl_dir / "flight_roster.json").read_text(encoding="utf-8"))
    assert roster["active_roles"].get("ancestro_directo") == {
        "threadId": "mcp:supervisor-thread",
        "session_code": "SUP-1",
    }
    assert order.count("ancestro_directo") == 1
    assert order.index("ancestro_directo") < order.index("write_supervisor")
    log_lines = [
        json.loads(x)
        for x in (fl_dir / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if x.strip()
    ]
    assert any(x.get("change") == "ancestro_directo_written" for x in log_lines)


def test_phase_a_sin_supervisora_previa_rechaza_sin_escribir(tmp_path: Path) -> None:
    """phase_a rejects three malformed previous-supervisor shapes before any write.

    Before: three fixture variants each break active_roles.supervisor differently
        (missing key, not a dict, empty identity fields), tried sequentially in this
        single test function (never @pytest.mark.parametrize: see WOT-2026-194b contract).
    During: phase_a runs against each variant.
    After: each variant raises RotationRejectedError and leaves roster, registry, and
        change log byte-identical to their pre-call state, with no ancestro_directo written.
    """
    module = _load_module_under_test()
    rotation_rejected_error = module.RotationRejectedError

    cases = [
        ("clave_ausente", {"omit_supervisor": True}),
        ("no_es_dict", {"supervisor_override": "no-es-un-dict"}),
        (
            "campos_vacios",
            {"supervisor_override": {"threadId": "", "session_code": "SUP-1"}},
        ),
    ]
    for label, kwargs in cases:
        case_root = tmp_path / label
        case_root.mkdir()
        fl_dir = _make_fixtures(case_root, **kwargs)
        backups_dir = case_root / "backups"
        backups_dir.mkdir()
        before = {name: (fl_dir / name).read_bytes() for name in FILES}
        args = _make_phase_a_args()
        with pytest.raises(rotation_rejected_error):
            module.phase_a(fl_dir, args, backups_dir, "TEST")
        after = {name: (fl_dir / name).read_bytes() for name in FILES}
        assert before == after, f"caso {label}: ficheros mutados"
        roster = json.loads((fl_dir / "flight_roster.json").read_text(encoding="utf-8"))
        assert "ancestro_directo" not in roster["active_roles"], f"caso {label}"


def test_phase_a_fallo_en_escritura_atomica_deja_roster_valido_y_sin_campo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An atomic write failure restores the roster to phase-A entry bytes.

    Before: phase_a has already written the orchestrator rotation; a wrapper around
        write_ancestro_directo snapshots the roster bytes right before delegating to the
        real writer, then installs a scoped _atomic_write_json failure ONLY around that
        delegated call (never around phase_a's earlier writes) unless WOT_194B_MUTANT is
        exactly "m03_sin_inyeccion" (the negative control that skips the injection).
    During: phase_a runs once.
    After: with the injection active, the failure propagates out of phase_a, the wrapper
        ran exactly once, and the roster is byte-identical to phase-A entry bytes while
        differing from the pre-write snapshot, with no ancestro_directo field.
    """
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    before = (fl_dir / "flight_roster.json").read_bytes()

    snapshot: dict[str, bytes] = {}
    calls = {"count": 0}
    real_ancestro = module.W.write_ancestro_directo
    mutant = os.environ.get("WOT_194B_MUTANT")

    def _wrapped(roster_path, **kwargs):
        calls["count"] += 1
        snapshot["bytes"] = Path(roster_path).read_bytes()
        if mutant == "m03_sin_inyeccion":
            return real_ancestro(roster_path, **kwargs)
        original_atomic = module.W._atomic_write_json

        def _failing_atomic_write(*args, **kwargs2):
            raise OSError("fallo inyectado de escritura atomica (WOT-2026-194b m-03)")

        module.W._atomic_write_json = _failing_atomic_write
        try:
            return real_ancestro(roster_path, **kwargs)
        finally:
            module.W._atomic_write_json = original_atomic

    monkeypatch.setattr(module.W, "write_ancestro_directo", _wrapped)

    args = _make_phase_a_args()

    with pytest.raises(OSError):
        module.phase_a(fl_dir, args, backups_dir, "TEST")

    assert calls["count"] == 1
    after = Path(fl_dir / "flight_roster.json").read_bytes()
    assert after == before
    assert after != snapshot["bytes"]
    roster = json.loads(after.decode("utf-8"))
    assert "ancestro_directo" not in roster["active_roles"]


def _join_while_rounds_advance(
    threads: list[threading.Thread], finished: dict[str, list[float]]
) -> None:
    """Wait for racing threads, failing only when no round finishes for 30 s.

    Before: the threads are daemon threads already started; finished maps each
        thread name to the monotonic timestamps of its rounds that ended
        without error.
    During: poll both threads; the 30 s window is shared and restarts every time
        either thread finishes a round. A round that ends with an error is never
        recorded, so it does not count as progress. There is no total time limit.
    After: returns as soon as both threads are dead, or calls pytest.fail with
        the number of rounds each thread finished.
    """
    started = time.monotonic()
    while any(thread.is_alive() for thread in threads):
        last = max([started, *(times[-1] for times in finished.values() if times)])
        if time.monotonic() - last >= 30:
            counts = ", ".join(
                f"{name}={len(times)}" for name, times in finished.items()
            )
            pytest.fail(f"sin avance en 30 s; rondas acabadas: {counts}")
        for thread in threads:
            thread.join(timeout=0.1)


def test_relevo_suite_mutex_cierra_toctou_bajo_concurrencia_real(  # noqa: C901
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The suite mutex serializes the real phase-A/runner race.

    Before: two temporary Git worktrees share one toy git-common-dir and both
        contenders are released from a barrier immediately before acquiring
        the suite mutex.
    During: repeat both races 50 times; there is no total time limit, and both
        races fail only if neither thread finishes an error-free round for 30 s.
        The threads are daemon threads.
    After: each thread finishes its 50 rounds; the production protocol has
        exactly one winner in every round and zero rounds where both contenders
        proceed, while the old two-lock protocol reproduces at least one
        collision.
    """
    module = _load_module()
    coordination = module._coordination
    phase_root, runner_root = _init_fixture_git_worktrees(tmp_path)
    phase_paths = coordination.resolve_coordination_paths(phase_root)
    runner_paths = coordination.resolve_coordination_paths(runner_root)
    assert phase_paths.cross_worktree_lock == runner_paths.cross_worktree_lock
    assert phase_paths.worktree_root != runner_paths.worktree_root

    monkeypatch.setattr(coordination, "PROJECT_ROOT", runner_root)
    monkeypatch.setattr(
        coordination, "CROSS_WORKTREE_LOCK_DIR", phase_paths.cross_worktree_lock.parent
    )
    monkeypatch.setattr(
        coordination, "CROSS_WORKTREE_LOCK_FILE", phase_paths.cross_worktree_lock
    )
    monkeypatch.setattr(coordination, "RELEVO_LOCK_FILE", phase_paths.relevo_lock)
    monkeypatch.setattr(
        coordination, "RELEVO_SUITE_MUTEX", phase_paths.relevo_suite_mutex
    )
    phase_paths.cross_worktree_lock.parent.mkdir(parents=True, exist_ok=True)
    rounds = 50
    args = _make_phase_a_args()

    def run_production_race() -> list[tuple[bool, bool]]:  # noqa: C901
        """Run synchronized production contenders and return per-round results."""
        start = threading.Barrier(2)
        observed = [[False, False] for _ in range(rounds)]
        errors: list[BaseException] = []
        finished: dict[str, list[float]] = {
            "phase-a-race": [],
            "runner-race": [],
        }

        def phase_worker() -> None:
            for index in range(rounds):
                failed = False
                paths = None
                proceeded = False
                try:
                    start.wait(timeout=10)
                    try:
                        paths, _ = module._start_relevo(phase_root, "A", "TEST", args)
                    except module.RotationRejectedError:
                        pass
                    else:
                        proceeded = True
                        observed[index][0] = True
                except BaseException as exc:  # pragma: no cover - failure relay
                    failed = True
                    errors.append(exc)
                finally:
                    try:
                        start.wait(timeout=10)
                    except (threading.BrokenBarrierError, TimeoutError) as exc:
                        failed = True
                        errors.append(exc)
                if proceeded and paths is not None:
                    try:
                        module._finish_relevo(paths)
                    except BaseException as exc:  # pragma: no cover - failure relay
                        failed = True
                        errors.append(exc)
                if not failed:
                    finished["phase-a-race"].append(time.monotonic())

        def runner_worker() -> None:
            for index in range(rounds):
                failed = False
                acquired = False
                try:
                    start.wait(timeout=10)
                    result = coordination.acquire_cross_worktree_lock(level="all")
                    acquired = result.acquired
                    observed[index][1] = acquired
                except BaseException as exc:  # pragma: no cover - failure relay
                    failed = True
                    errors.append(exc)
                finally:
                    try:
                        start.wait(timeout=10)
                    except (threading.BrokenBarrierError, TimeoutError) as exc:
                        failed = True
                        errors.append(exc)
                if acquired:
                    try:
                        coordination.release_cross_worktree_lock()
                    except BaseException as exc:  # pragma: no cover - failure relay
                        failed = True
                        errors.append(exc)
                if not failed:
                    finished["runner-race"].append(time.monotonic())

        threads = [
            threading.Thread(target=phase_worker, name="phase-a-race", daemon=True),
            threading.Thread(target=runner_worker, name="runner-race", daemon=True),
        ]
        for thread in threads:
            thread.start()
        _join_while_rounds_advance(threads, finished)
        assert not errors, errors
        assert {name: len(times) for name, times in finished.items()} == {
            "phase-a-race": 50,
            "runner-race": 50,
        }
        return [tuple(pair) for pair in observed]

    production_results = run_production_race()
    assert all(sum(result) == 1 for result in production_results)
    assert sum(all(result) for result in production_results) == 0
    assert not phase_paths.relevo_lock.exists()
    assert not phase_paths.cross_worktree_lock.exists()
    assert not phase_paths.relevo_suite_mutex.exists()

    def run_legacy_two_lock_control() -> list[tuple[bool, bool]]:  # noqa: C901
        """Reproduce the old race by synchronizing both reads before writes."""
        start = threading.Barrier(2)
        after_read = threading.Barrier(2)
        observed = [[False, False] for _ in range(rounds)]
        errors: list[BaseException] = []
        finished: dict[str, list[float]] = {
            "legacy-phase-a": [],
            "legacy-runner": [],
        }

        def legacy_phase_worker() -> None:
            for index in range(rounds):
                failed = False
                saw_free = False
                try:
                    start.wait(timeout=10)
                    saw_free = (
                        coordination.read_live_cross_worktree_holder(
                            phase_paths.cross_worktree_lock
                        )
                        is None
                    )
                    after_read.wait(timeout=10)
                    if saw_free:
                        phase_paths.relevo_lock.write_text(
                            json.dumps(
                                {
                                    "pid": os.getpid(),
                                    "started_at": "fixture",
                                    "phase": "A",
                                    "worktree": str(phase_paths.worktree_root),
                                }
                            ),
                            encoding="utf-8",
                        )
                        observed[index][0] = True
                except BaseException as exc:  # pragma: no cover - failure relay
                    failed = True
                    errors.append(exc)
                finally:
                    try:
                        start.wait(timeout=10)
                    except (threading.BrokenBarrierError, TimeoutError) as exc:
                        failed = True
                        errors.append(exc)
                if saw_free:
                    phase_paths.relevo_lock.unlink(missing_ok=True)
                if not failed:
                    finished["legacy-phase-a"].append(time.monotonic())

        def legacy_runner_worker() -> None:
            for index in range(rounds):
                failed = False
                saw_free = False
                try:
                    start.wait(timeout=10)
                    saw_free = (
                        coordination.read_live_relevo_holder(phase_paths.relevo_lock)
                        is None
                    )
                    after_read.wait(timeout=10)
                    if saw_free:
                        phase_paths.cross_worktree_lock.write_text(
                            json.dumps(
                                {
                                    "pid": os.getpid(),
                                    "started_at": "fixture",
                                    "cwd": str(runner_root),
                                    "worktree": str(runner_paths.worktree_root),
                                    "level": "all",
                                }
                            ),
                            encoding="utf-8",
                        )
                        observed[index][1] = True
                except BaseException as exc:  # pragma: no cover - failure relay
                    failed = True
                    errors.append(exc)
                finally:
                    try:
                        start.wait(timeout=10)
                    except (threading.BrokenBarrierError, TimeoutError) as exc:
                        failed = True
                        errors.append(exc)
                if saw_free:
                    phase_paths.cross_worktree_lock.unlink(missing_ok=True)
                if not failed:
                    finished["legacy-runner"].append(time.monotonic())

        threads = [
            threading.Thread(
                target=legacy_phase_worker, name="legacy-phase-a", daemon=True
            ),
            threading.Thread(
                target=legacy_runner_worker, name="legacy-runner", daemon=True
            ),
        ]
        for thread in threads:
            thread.start()
        _join_while_rounds_advance(threads, finished)
        assert not errors, errors
        assert {name: len(times) for name, times in finished.items()} == {
            "legacy-phase-a": 50,
            "legacy-runner": 50,
        }
        return [tuple(pair) for pair in observed]

    legacy_results = run_legacy_two_lock_control()
    assert sum(all(result) for result in legacy_results) >= 1


def test_phase_a_blocks_live_canonical_suite_before_writing(tmp_path: Path) -> None:
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    _init_fixture_git(fl_dir)
    lock_file = _write_suite_lock(module, fl_dir, level="all")
    before = {name: (fl_dir / name).read_bytes() for name in FILES}

    with pytest.raises(module.RotationRejectedError, match="suite canonica"):
        module.phase_a(fl_dir, _make_phase_a_args(), tmp_path / "backups", "TEST")

    assert not module._coordination.resolve_coordination_paths(
        fl_dir
    ).relevo_lock.exists()
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert lock_file.exists()


def test_phase_b_blocks_live_suite_without_clearing_relevo_marker(
    tmp_path: Path,
) -> None:
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    _init_fixture_git(fl_dir)
    paths = module._coordination.resolve_coordination_paths(fl_dir)
    paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.relevo_lock.write_text(
        json.dumps({"pid": os.getpid(), "phase": "A"}), encoding="utf-8"
    )
    _write_suite_lock(module, fl_dir, level="all")
    before = {name: (fl_dir / name).read_bytes() for name in FILES}

    with pytest.raises(module.RotationRejectedError, match="suite canonica"):
        module.phase_b(fl_dir, _make_phase_a_args(), "TEST")

    assert paths.relevo_lock.read_text(encoding="utf-8") == json.dumps(
        {"pid": os.getpid(), "phase": "A"}
    )
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before


def test_phase_a_allows_unit_suite_and_records_forced_override(
    tmp_path: Path,
) -> None:
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    _init_fixture_git(fl_dir)
    _write_suite_lock(module, fl_dir, level="all")
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    args = _make_phase_a_args(force_rotacion_con_suite_viva="motivo fixture")

    module.phase_a(fl_dir, args, backups_dir, "TEST")

    rows = [
        json.loads(line)
        for line in (fl_dir / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    override = next(row for row in rows if "forced_suite_override" in row)
    assert override["forced_suite_override"]["motivo"] == "motivo fixture"
    assert override["forced_suite_override"]["actor"] == "TEST"
    assert override["forced_suite_override"]["ts"]

    journal = module._read_journal(fl_dir)
    receipt_path = fl_dir / "diseno" / "RECIBO_ACK_CO-11.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(
        receipt_path,
        {
            "relevo_id": journal["relevo_id"],
            "out_code": args.out_code,
            "out_thread": args.out_thread,
            "in_code": args.in_code,
            "in_thread": args.in_thread,
            "ack_ts": journal["phase_a_ts"],
            "nonce": "forced-override-test",
            "by": "SUP-1",
            "actor_thread": journal["actor_thread"],
            "actor_code": journal["actor_code"],
        },
    )
    args.ack_receipt = str(receipt_path)
    module.phase_b(fl_dir, args, "TEST")
    assert not module._coordination.resolve_coordination_paths(
        fl_dir
    ).relevo_lock.exists()


def _state_586c(fl: Path) -> dict[str, bytes | None]:
    """Capture roster, registry, and journal bytes before a phase-A call."""
    return {
        name: (fl / name).read_bytes() if (fl / name).exists() else None
        for name in (
            "flight_roster.json",
            "session_registry.json",
            "relevo_journal.json",
        )
    }


def _world_586c(tmp_path: Path, *, journal: bool = True):
    """Build the isolated phase-A world required by the WOT-2026-586c table."""
    module = _load_module_under_test()
    fl = _make_fixtures(tmp_path)
    if journal:
        _write_json(
            fl / "relevo_journal.json",
            {
                "relevo_id": "previo",
                "state": "B_DONE",
                "out_thread": "mcp:a",
                "in_thread": "mcp:b",
            },
        )
    (fl / "roster_changes.jsonl").write_bytes(b'{"change": "seed"}\n')
    backups = tmp_path / "backups"
    backups.mkdir()
    return module, fl, backups


def _marker_586c(module, fl: Path) -> Path:
    """Resolve the shared coordination marker without assuming its location."""
    return module._coordination.resolve_coordination_paths(fl).relevo_lock


def _edit_registry_586c(fl: Path, change) -> None:
    """Apply one mutation to the isolated session registry."""
    path = fl / "session_registry.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    _write_json(path, data)


def _assert_nothing_written_586c(
    module, fl: Path, backups: Path, before: dict[str, bytes | None]
) -> None:
    """Assert that rejected phase A left every tracked surface untouched."""
    assert _state_586c(fl) == before
    assert (fl / "roster_changes.jsonl").read_bytes() == b'{"change": "seed"}\n'
    assert list(backups.iterdir()) == []
    assert not _marker_586c(module, fl).exists()


def _copies_586c(backups: Path) -> tuple[str, str]:
    """Return the two phase-A backup paths named by restoration diagnostics."""
    return (
        str(backups / "flight_roster.json.pre_rotacion_co11"),
        str(backups / "session_registry.json.pre_rotacion_co11"),
    )


def _run_a_586c(module, fl: Path, backups: Path, **over):
    """Run phase A with the compact fixture arguments."""
    return module.phase_a(fl, _make_phase_a_args(**over), backups, "SUP-1")


def _fail_586c(
    monkeypatch,
    owner,
    name: str,
    error: OSError,
    *,
    at: int | None = 1,
    on_fail=None,
):
    """Wrap one callable, preserving its real side effects before failure."""
    calls = []

    def wrapped(*args, **kwargs):
        calls.append(len(calls) + 1)
        result = getattr(owner, name + "_real")(*args, **kwargs)
        if at is None or calls[-1] == at:
            if on_fail is not None:
                on_fail()
            raise error
        return result

    real = getattr(owner, name)
    monkeypatch.setattr(owner, name + "_real", real, raising=False)
    monkeypatch.setattr(owner, name, wrapped)
    return calls


@pytest.mark.parametrize(
    ("case", "payload"),
    [
        ("bom", b'\xef\xbb\xbf{"state": "B_DONE"}'),
        ("truncated", b'{"state": "B_'),
        ("unknown", b'{"state": "NOPE"}'),
    ],
)
def test_586c_c01_unreadable_journal(case, payload, tmp_path, capsys) -> None:
    """Reject every unreadable or unknown prior journal before copying."""
    module, fl, backups = _world_586c(tmp_path)
    (fl / "relevo_journal.json").write_bytes(payload)
    before = _state_586c(fl)
    with pytest.raises(module.RotationRejectedError, match="journal"):
        _run_a_586c(module, fl, backups)
    _assert_nothing_written_586c(module, fl, backups, before)


@pytest.mark.parametrize(
    "with_journal", [False, True], ids=["without_journal", "with_journal"]
)
def test_586c_c02_healthy_phase_a(with_journal, tmp_path, capsys) -> None:
    """Complete a healthy phase A with and without a prior journal."""
    module, fl, backups = _world_586c(tmp_path, journal=with_journal)
    before = _state_586c(fl)
    _run_a_586c(module, fl, backups)
    roster = json.loads((fl / "flight_roster.json").read_text(encoding="utf-8"))
    registry = json.loads((fl / "session_registry.json").read_text(encoding="utf-8"))
    journal = json.loads((fl / "relevo_journal.json").read_text(encoding="utf-8"))
    assert journal["state"] == "A_DONE"
    assert roster["active_roles"]["orquestador"]["session_code"] == IN_CODE
    assert roster["active_roles"]["orquestador"]["estado"] == "PENDIENTE_ACK"
    assert registry["orquestador_activo"] == IN_CODE
    assert not _marker_586c(module, fl).exists()
    assert (backups / "flight_roster.json.pre_rotacion_co11").read_bytes() == before[
        "flight_roster.json"
    ]
    assert (backups / "session_registry.json.pre_rotacion_co11").read_bytes() == before[
        "session_registry.json"
    ]
    assert "FASE A FALLIDA" not in capsys.readouterr().err


@pytest.mark.parametrize("missing", [OUT_CODE, "SUP-1"], ids=["outgoing", "supervisor"])
def test_586c_c03_missing_row(missing, tmp_path, capsys) -> None:
    """Reject a registry missing either required identity row."""
    module, fl, backups = _world_586c(tmp_path)
    _edit_registry_586c(
        fl,
        lambda data: data["sessions"].__setitem__(
            slice(None),
            [row for row in data["sessions"] if row["code"] != missing],
        ),
    )
    before = _state_586c(fl)
    with pytest.raises(module.RotationRejectedError, match=missing) as info:
        _run_a_586c(module, fl, backups)
    assert "PRE-A" not in str(info.value)
    _assert_nothing_written_586c(module, fl, backups, before)


def test_586c_c04_missing_chain(tmp_path, capsys) -> None:
    """Reject a registry without cadena_consulta."""
    module, fl, backups = _world_586c(tmp_path)
    _edit_registry_586c(fl, lambda data: data.pop("cadena_consulta"))
    before = _state_586c(fl)
    with pytest.raises(module.RotationRejectedError, match="cadena_consulta") as info:
        _run_a_586c(module, fl, backups)
    assert "PRE-A" not in str(info.value)
    _assert_nothing_written_586c(module, fl, backups, before)


def test_586c_c05_row_without_code(tmp_path, capsys) -> None:
    """Reject a registry row without code."""
    module, fl, backups = _world_586c(tmp_path)
    _edit_registry_586c(fl, lambda data: data["sessions"].append({"role": "triaje"}))
    before = _state_586c(fl)
    with pytest.raises(module.RotationRejectedError, match="code") as info:
        _run_a_586c(module, fl, backups)
    assert "PRE-A" not in str(info.value)
    _assert_nothing_written_586c(module, fl, backups, before)


def test_586c_c06_entrant_of_another_thread(tmp_path, capsys) -> None:
    """Reject an incoming pending row belonging to another thread."""
    module, fl, backups = _world_586c(tmp_path)
    _edit_registry_586c(
        fl,
        lambda data: next(
            row for row in data["sessions"] if row["code"] == IN_CODE
        ).__setitem__("threadId", "mcp:otro"),
    )
    before = _state_586c(fl)
    with pytest.raises(AssertionError, match="NO como PENDIENTE"):
        _run_a_586c(module, fl, backups)
    assert "NO como PENDIENTE" not in capsys.readouterr().err
    _assert_nothing_written_586c(module, fl, backups, before)


def test_586c_c07_retry_keeps_backups(tmp_path, capsys) -> None:
    """Reject a retry and preserve all artifacts from the first phase A."""
    module, fl, backups = _world_586c(tmp_path)
    _run_a_586c(module, fl, backups)
    assert not _marker_586c(module, fl).exists()
    after_first = _state_586c(fl)
    log_after_first = (fl / "roster_changes.jsonl").read_bytes()
    backups_after_first = {path.name: path.read_bytes() for path in backups.iterdir()}
    module._finish_relevo(module._coordination.resolve_coordination_paths(fl))
    with pytest.raises(AssertionError, match="estado inicial esperado"):
        _run_a_586c(
            module,
            fl,
            backups,
            actor_thread=OUT_THREAD,
            actor_code=OUT_CODE,
        )
    assert _state_586c(fl) == after_first
    assert (fl / "roster_changes.jsonl").read_bytes() == log_after_first
    assert {
        path.name: path.read_bytes() for path in backups.iterdir()
    } == backups_after_first
    assert not _marker_586c(module, fl).exists()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("roster_pendiente", ["roster1"]),
        ("roster_identidad", ["roster1", "roster2"]),
        ("registro", ["roster1", "roster2", "registro"]),
        ("ancestro", ["roster1", "roster2", "registro", "roster3"]),
        ("supervisora", ["roster1", "roster2", "registro", "roster3", "roster4"]),
        ("diario", ["roster1", "roster2", "registro", "roster3", "roster4", "diario"]),
        (
            "actor",
            ["roster1", "roster2", "registro", "roster3", "roster4", "diario", "actor"],
        ),
        (
            "override",
            [
                "roster1",
                "roster2",
                "registro",
                "roster3",
                "roster4",
                "diario",
                "actor",
                "override",
            ],
        ),
    ],
)
def test_586c_c08_any_failed_write_is_undone(
    failure, expected, tmp_path, monkeypatch, capsys
) -> None:
    """Undo each of the eight durable phase-A write points."""
    module, fl, backups = _world_586c(tmp_path)
    if failure == "override":
        _init_fixture_git(fl)
        _write_suite_lock(module, fl, level="all")
    before = _state_586c(fl)
    error = OSError(f"fallo {failure}")
    writes = []
    observed = {}
    failure_label = {
        "roster_pendiente": "roster1",
        "roster_identidad": "roster2",
        "ancestro": "roster3",
        "supervisora": "roster4",
    }.get(failure, failure)

    def maybe_fail(label):
        writes.append(label)
        if label == failure_label:
            observed["state"] = _state_586c(fl)
            observed["marker"] = _marker_586c(module, fl).exists()
            raise error

    real_atomic = module.W._atomic_write_json
    atomic_count = 0

    def atomic(path, data):
        nonlocal atomic_count
        result = real_atomic(path, data)
        if Path(path).name == "flight_roster.json":
            atomic_count += 1
            maybe_fail(f"roster{atomic_count}")
        return result

    monkeypatch.setattr(module.W, "_atomic_write_json", atomic)

    def wrap(name, label):
        real = getattr(module, name)

        def wrapped(*args, **kwargs):
            result = real(*args, **kwargs)
            maybe_fail(label)
            return result

        monkeypatch.setattr(module, name, wrapped)

    wrap("save_registry", "registro")
    wrap("_write_journal", "diario")
    wrap("_append_actor_identity_record", "actor")
    wrap("_append_override", "override")
    over = {"force_rotacion_con_suite_viva": "motivo"} if failure == "override" else {}
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups, **over)
    assert info.value is error
    assert writes == expected
    assert observed["state"] != before
    assert observed["marker"] is True
    assert _state_586c(fl) == before
    assert not _marker_586c(module, fl).exists()
    err = capsys.readouterr().err
    assert "FASE A FALLIDA Y RESTAURADA:" in err
    assert "SIN RESTAURAR" not in err
    assert module.W._atomic_write_json is atomic


def test_586c_c08_linea_cambios(tmp_path, monkeypatch, capsys) -> None:
    """Restore after the first ledger line and after the failure annotation."""
    module, fl, backups = _world_586c(tmp_path)
    before = _state_586c(fl)
    error = OSError("fallo linea_cambios")
    writes = []
    change_calls = []
    observed = {}

    real_atomic = module.W._atomic_write_json

    def atomic(path, data):
        result = real_atomic(path, data)
        if Path(path).name == "flight_roster.json":
            writes.append("roster1")
        return result

    monkeypatch.setattr(module.W, "_atomic_write_json", atomic)
    real_change = module.W._append_change_line

    def append_change(*args, **kwargs):
        real_change(*args, **kwargs)
        change_calls.append(1)
        observed.setdefault("state", _state_586c(fl))
        observed.setdefault("marker", _marker_586c(module, fl).exists())
        raise error

    monkeypatch.setattr(module.W, "_append_change_line", append_change)
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert writes == ["roster1"]
    assert len(change_calls) == 2
    assert observed["state"] != before
    assert observed["marker"] is True
    assert _state_586c(fl) == before
    assert not _marker_586c(module, fl).exists()
    err = capsys.readouterr().err
    assert "FASE A FALLIDA Y RESTAURADA:" in err
    assert "SIN RESTAURAR" not in err
    assert module.W._atomic_write_json is atomic


def test_586c_c09_new_journal_is_removed(tmp_path, monkeypatch) -> None:
    """Remove a journal created before a later phase-A failure."""
    module, fl, backups = _world_586c(tmp_path, journal=False)
    before = _state_586c(fl)
    error = OSError("actor")

    def journal_seen():
        assert (fl / "relevo_journal.json").exists()

    _fail_586c(
        monkeypatch,
        module,
        "_append_actor_identity_record",
        error,
        on_fail=journal_seen,
    )
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert _state_586c(fl)["relevo_journal.json"] is None
    assert _state_586c(fl)["flight_roster.json"] == before["flight_roster.json"]
    assert _state_586c(fl)["session_registry.json"] == before["session_registry.json"]
    assert not _marker_586c(module, fl).exists()


def test_586c_c10_locked_journal(tmp_path, monkeypatch, capsys) -> None:
    """Restore the other surfaces when the journal replacement is locked."""
    module, fl, backups = _world_586c(tmp_path)
    before = _state_586c(fl)
    real_replace = module.os.replace

    def replace(src, dst):
        if Path(dst).name == "relevo_journal.json":
            raise error
        return real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", replace)
    error = PermissionError("journal bloqueado")
    with pytest.raises(PermissionError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert _state_586c(fl) == before
    assert list(fl.glob("relevo_journal.json*.tmp")) == []
    err = capsys.readouterr().err
    assert "FASE A FALLIDA Y RESTAURADA:" in err
    assert "SIN RESTAURAR" not in err


def test_586c_c11_failure_is_logged_after_restoring(
    tmp_path, monkeypatch, capsys
) -> None:
    """Record phase_a_failed only after the three surfaces are restored."""
    module, fl, backups = _world_586c(tmp_path)
    before = _state_586c(fl)
    error = OSError("registro roto")
    _fail_586c(monkeypatch, module, "save_registry", error)
    observed = {}

    real_change = module.W._append_change_line

    def append_change(*args, **kwargs):
        if kwargs.get("change") == "phase_a_failed":
            observed["state"] = _state_586c(fl)
        return real_change(*args, **kwargs)

    monkeypatch.setattr(module.W, "_append_change_line", append_change)
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert observed["state"] == before
    lines = (fl / "roster_changes.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    failed = [row for row in rows if row["change"] == "phase_a_failed"]
    assert len(failed) == 1
    assert lines[0] == '{"change": "seed"}'
    assert failed[0] is rows[-1]
    assert "CO-10 -> CO-11" in failed[0]["detail"]
    assert "restaurado=si" in failed[0]["detail"]
    assert "OSError" in failed[0]["detail"]
    assert "registro roto" in failed[0]["detail"]


def test_586c_c12_marker_is_released(tmp_path, monkeypatch) -> None:
    """Release the marker after a phase-A write failure."""
    module, fl, backups = _world_586c(tmp_path)
    error = OSError("registro original")
    marker_seen = []

    def on_fail():
        marker_seen.append(_marker_586c(module, fl).exists())

    _fail_586c(
        monkeypatch,
        module,
        "save_registry",
        error,
        on_fail=on_fail,
    )
    with pytest.raises(OSError):
        _run_a_586c(module, fl, backups)
    assert marker_seen == [True]
    assert not _marker_586c(module, fl).exists()


def test_586c_c12b_marker_release_failure(tmp_path, monkeypatch, capsys) -> None:
    """Preserve the original phase-A error when marker release also fails."""
    module, fl, backups = _world_586c(tmp_path)
    before = _state_586c(fl)
    error = OSError("registro original")
    _fail_586c(monkeypatch, module, "save_registry", error)

    def finish(paths):
        raise PermissionError("fin")

    monkeypatch.setattr(module, "_finish_relevo", finish)
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert "fin" in capsys.readouterr().err
    assert _state_586c(fl) == before


def test_586c_c12c_read_failure_frees_marker(tmp_path, monkeypatch) -> None:
    """Release the marker when the pre-write roster read fails."""
    module, fl, backups = _world_586c(tmp_path)
    before = _state_586c(fl)
    error = OSError("roster read")

    real = module.W._read_roster
    calls = []

    def read(path):
        calls.append(1)
        if len(calls) == 1:
            assert _marker_586c(module, fl).exists()
            raise error
        return real(path)

    monkeypatch.setattr(module.W, "_read_roster", read)
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    _assert_nothing_written_586c(module, fl, backups, before)


def test_586c_c13_failed_restoration(tmp_path, monkeypatch, capsys) -> None:
    """Report restoration failure and the two preserved backup paths."""
    module, fl, backups = _world_586c(tmp_path)
    before = _state_586c(fl)
    error = OSError("registro original")
    real_save = module.save_registry
    active = False

    def save(path, data):
        nonlocal active
        real_save(path, data)
        active = True
        raise error

    real_replace = module.os.replace

    def replace(src, dst):
        if active and Path(dst).name == "flight_roster.json":
            raise PermissionError("roster protegido")
        return real_replace(src, dst)

    monkeypatch.setattr(module, "save_registry", save)
    monkeypatch.setattr(module.os, "replace", replace)
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    err = capsys.readouterr().err
    assert "FASE A FALLIDA SIN RESTAURAR:" in err
    assert "flight_roster.json" in err
    assert _copies_586c(backups)[0] in err
    assert _copies_586c(backups)[1] in err
    assert Path(_copies_586c(backups)[0]).read_bytes() == before["flight_roster.json"]
    assert (
        Path(_copies_586c(backups)[1]).read_bytes() == before["session_registry.json"]
    )
    assert "Y RESTAURADA" not in err
    lines = (fl / "roster_changes.jsonl").read_text(encoding="utf-8").splitlines()
    assert "restaurado=no" in lines[-1]


@pytest.mark.parametrize("which", ["roster", "registro", "diario"])
def test_586c_c17a_foreign_write_after_ours(
    which, tmp_path, monkeypatch, capsys
) -> None:
    """Refuse restoration after a foreign write replaces a tracked surface."""
    module, fl, backups = _world_586c(tmp_path)
    targets = {
        "roster": fl / "flight_roster.json",
        "registro": fl / "session_registry.json",
        "diario": fl / "relevo_journal.json",
    }
    observed = {}

    def foreign_write():
        targets[which].write_bytes(b"ajeno\n")
        observed["state"] = _state_586c(fl)

    error = OSError("actor")
    _fail_586c(
        monkeypatch,
        module,
        "_append_actor_identity_record",
        error,
        on_fail=foreign_write,
    )
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert _state_586c(fl) == observed["state"]
    err = capsys.readouterr().err
    assert "SIN RESTAURAR:" in err
    assert targets[which].name in err
    assert _copies_586c(backups)[0] in err
    assert _copies_586c(backups)[1] in err
    assert "Y RESTAURADA" not in err


def test_586c_c17b_foreign_write_before_ours(tmp_path, monkeypatch, capsys) -> None:
    """Preserve a registry write that arrives before phase A's registry write."""
    module, fl, backups = _world_586c(tmp_path)
    observed = {}
    real_change = module.W._append_change_line

    def append_change(*args, **kwargs):
        result = real_change(*args, **kwargs)
        if kwargs.get("change") == "orquestador_rotation":
            _edit_registry_586c(fl, lambda data: data.update({"ajeno": 1}))
        return result

    monkeypatch.setattr(module.W, "_append_change_line", append_change)
    error = OSError("registro")
    _fail_586c(
        monkeypatch,
        module,
        "save_registry",
        error,
        on_fail=lambda: observed.update(state=_state_586c(fl)),
    )
    with pytest.raises(OSError) as info:
        _run_a_586c(module, fl, backups)
    assert info.value is error
    assert _state_586c(fl) == observed["state"]
    assert json.loads((fl / "session_registry.json").read_text())["ajeno"] == 1
    err = capsys.readouterr().err
    assert "SIN RESTAURAR:" in err
    assert "session_registry.json" in err


def test_586c_c17c_foreign_write_without_failure(tmp_path, monkeypatch, capsys) -> None:
    """Keep a foreign registry field when phase A completes successfully."""
    module, fl, backups = _world_586c(tmp_path)
    real_change = module.W._append_change_line

    def append_change(*args, **kwargs):
        result = real_change(*args, **kwargs)
        if kwargs.get("change") == "orquestador_rotation":
            _edit_registry_586c(fl, lambda data: data.update({"ajeno": 1}))
        return result

    monkeypatch.setattr(module.W, "_append_change_line", append_change)
    _run_a_586c(module, fl, backups)
    registry = json.loads((fl / "session_registry.json").read_text(encoding="utf-8"))
    assert registry["ajeno"] == 1
    assert json.loads((fl / "relevo_journal.json").read_text())["state"] == "A_DONE"
    assert "FASE A FALLIDA" not in capsys.readouterr().err


def test_586c_c14_rehearsal_bad_journal(tmp_path) -> None:
    """Reject a rehearsal with an unreadable journal without touching real files."""
    module, fl, backups = _world_586c(tmp_path)
    (fl / "relevo_journal.json").write_bytes(b'\xef\xbb\xbf{"state": "B_DONE"}')
    before = _state_586c(fl)
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl),
        "--backups-dir",
        str(backups),
        "--rehearsal",
    )
    assert result.returncode != 0
    assert "journal" in result.stderr
    assert _state_586c(fl) == before
    assert (fl / "roster_changes.jsonl").read_bytes() == b'{"change": "seed"}\n'
    assert list(backups.iterdir()) == []
    assert module is not None


def test_586c_c14b_rehearsal_good_journal(tmp_path) -> None:
    """Complete a rehearsal while leaving its real files intact."""
    _module, fl, backups = _world_586c(tmp_path)
    before = _state_586c(fl)
    log_before = (fl / "roster_changes.jsonl").read_bytes()
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl),
        "--backups-dir",
        str(backups),
        "--rehearsal",
    )
    assert result.returncode == 0
    assert "FICHEROS REALES INTACTOS: True" in result.stdout
    assert _state_586c(fl) == before
    assert (fl / "roster_changes.jsonl").read_bytes() == log_before


def test_phase_a_missing_level_blocks_fail_closed(tmp_path: Path) -> None:
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    _init_fixture_git(fl_dir)
    _write_suite_lock(module, fl_dir, level=None)

    with pytest.raises(module.RotationRejectedError, match="suite canonica"):
        module.phase_a(fl_dir, _make_phase_a_args(), tmp_path / "backups", "TEST")


def _apply_phase_a(
    fl_dir: Path,
    package: Path,
    backups_dir: Path,
    *,
    handoff: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run apply-phase A with a real, non-marker incoming thread."""
    args = [
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--out-code",
        OUT_CODE,
        "--out-thread",
        OUT_THREAD,
        "--in-code",
        IN_CODE,
        "--in-thread",
        REAL_IN_THREAD,
        "--package",
        str(package.relative_to(fl_dir)),
        "--apply-phase",
        "A",
    ]
    if handoff is not None:
        args.extend(["--handoff", str(handoff)])
    return _run_cli(*args)


def _mutate_369f_arranque(package: Path, fl_dir: Path, kind: str) -> str:
    """Alter one dynamic ARRANQUE value through one exact replacement.

    Before: ``package`` is the valid fixture ARRANQUE and ``fl_dir`` contains
        its materialized daily manifest.
    During: replace exactly one complete value for mode, path, or SHA-256.
    After: write the changed UTF-8 package and return the expected cause text.
    """
    original = package.read_text(encoding="utf-8")
    manifest = next((fl_dir / "diseno").glob("MANIFIESTO_ARRANQUE_ROLES_*.md"))
    current_path = str(manifest).replace("\\", "/")
    current_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if kind == "mode":
        old, new = "`off`", "`observe`"
        expected = "modo declarado 'observe', vigente 'off'"
    elif kind == "path":
        old, new = (
            f"`{current_path}`",
            "`"
            + current_path.replace(
                datetime.now(timezone.utc).strftime("%Y%m%d"), "20261222"
            )
            + "`",
        )
        expected = (
            f"ruta del MANIFIESTO declarada '{new[1:-1]}', vigente '{current_path}'"
        )
    elif kind == "sha":
        old, new = f"`{current_sha}`", "`" + "0" * 64 + "`"
        expected = f"sha256 declarado '{new[1:-1]}', vigente '{current_sha}'"
    else:
        raise AssertionError(f"alteracion desconocida: {kind}")
    assert original.count(old) == 1
    updated = original.replace(old, new, 1)
    assert updated != original
    package.write_text(updated, encoding="utf-8", newline="\n")
    assert package.read_text(encoding="utf-8") == updated
    return expected


def _snapshot_369f_tree(fl_dir: Path) -> dict[Path, bytes]:
    """Snapshot every file under an isolated flight directory."""
    return {
        path.relative_to(fl_dir): path.read_bytes()
        for path in fl_dir.rglob("*")
        if path.is_file()
    }


def _assert_369f_value_rejection(
    result: subprocess.CompletedProcess[str],
    fl_dir: Path,
    before: dict[str, bytes],
    expected: str,
) -> None:
    """Assert a value-only rejection without rotation side effects."""
    assert result.returncode != 0
    assert "PARIDAD ARRANQUE: rc 0" in result.stdout
    assert "ESTADO FIRMADO: rc 0" in result.stdout
    assert "HANDOFF: ok" in result.stdout
    assert "RECHAZO: ARRANQUE VALORES:" in result.stdout
    assert expected in result.stdout
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert not (fl_dir / "relevo_journal.json").exists()


def test_apply_phase_a_validates_real_package_and_writes(tmp_path: Path) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    before = {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    }

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PARIDAD ARRANQUE: rc 0" in result.stdout
    assert "ESTADO FIRMADO: rc 0" in result.stdout
    assert "HANDOFF: ok" in result.stdout
    assert "ARRANQUE VALORES: ok" in result.stdout
    after = {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    }
    assert after != before


@pytest.mark.parametrize("kind", ["mode", "path", "sha"])
def test_369f_apply_rejects_stale_arranque_value_without_writing(
    tmp_path: Path, kind: str
) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    expected = _mutate_369f_arranque(package, fl_dir, kind)
    before = {name: (fl_dir / name).read_bytes() for name in FILES}

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    _assert_369f_value_rejection(result, fl_dir, before, expected)


@pytest.mark.parametrize("kind", ["mode", "path", "sha"])
def test_369f_rehearsal_reports_stale_arranque_value_without_writing(
    tmp_path: Path, kind: str
) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    expected = _mutate_369f_arranque(package, fl_dir, kind)
    before = _snapshot_369f_tree(fl_dir)

    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--out-code",
        OUT_CODE,
        "--out-thread",
        OUT_THREAD,
        "--in-code",
        IN_CODE,
        "--in-thread",
        REAL_IN_THREAD,
        "--package",
        str(package.relative_to(fl_dir)),
        "--handoff",
        str(handoff),
        "--rehearsal",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ARRANQUE VALORES:" in result.stdout
    assert expected in result.stdout
    assert "RECHAZO:" not in result.stdout
    assert "FICHEROS REALES INTACTOS: True" in result.stdout
    assert _snapshot_369f_tree(fl_dir) == before


def test_369f_resolver_failure_rejects_missing_manifest_without_writing(
    tmp_path: Path,
) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    manifest = next((fl_dir / "diseno").glob("MANIFIESTO_ARRANQUE_ROLES_*.md"))
    manifest.unlink()
    before = {name: (fl_dir / name).read_bytes() for name in FILES}

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    assert result.returncode != 0
    assert "ARRANQUE VALORES:" in result.stdout
    assert "MANIFIESTO_ARRANQUE_ROLES_*.md" in result.stdout
    assert "encontradas 0" in result.stdout
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert not (fl_dir / "relevo_journal.json").exists()


def test_369f_arranque_manifest_path_accepts_backslashes(tmp_path: Path) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    manifest = next((fl_dir / "diseno").glob("MANIFIESTO_ARRANQUE_ROLES_*.md"))
    current_path = str(manifest).replace("\\", "/")
    backslash_path = current_path.replace("/", "\\")
    original = package.read_text(encoding="utf-8")
    updated = original.replace(f"`{current_path}`", f"`{backslash_path}`", 1)
    assert updated != original
    package.write_text(updated, encoding="utf-8", newline="\n")

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ARRANQUE VALORES: ok" in result.stdout


@pytest.mark.parametrize("kind", ["missing", "empty", "duplicate"])
def test_369f_arranque_extractor_fails_closed(tmp_path: Path, kind: str) -> None:
    module = _load_module_under_test()
    module.MOTOR = MOTOR_ROOT
    fl_dir, package, _handoff = _make_relevo_fixtures(tmp_path)
    if kind == "missing":
        package.unlink()
    elif kind == "empty":
        package.write_text("", encoding="utf-8", newline="\n")
    else:
        template = (
            MOTOR_ROOT / "prompts" / "vuelo_pilares_templates" / "ARRANQUE_PLANTILLA.md"
        ).read_text(encoding="utf-8")
        marker_line = next(
            line
            for line in template.splitlines()
            if line.count("{{CONSULT_MODE}}") == 1 and line.count("{{") == 1
        )
        with package.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(
                "\n" + marker_line.replace("{{CONSULT_MODE}}", "observe") + "\n"
            )

    cause = module._causa_valores_arranque(package, fl_dir)

    assert cause != "ok"
    if kind == "duplicate":
        assert "CONSULT_MODE" in cause


@pytest.mark.parametrize(
    "state", ["A_DONE", "B_INTENT", "B_DONE", "RB_INTENT", "RB_DONE"]
)
@pytest.mark.parametrize("fault_point", ["before", "after"])
def test_relevo_journal_transition_property_is_atomic_and_replayable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    fault_point: str,
) -> None:
    """T0: every journal state survives a failure and a replay.

    Before: an isolated flight directory contains no live journal.
    During: inject a failure immediately before or after the atomic replace,
        then replay the same transition.
    After: the journal is one of the canonical states and replay converges to
        byte-identical content without leaving a temporary file.
    """
    module = _load_module()
    journal_path = tmp_path / "flight" / "relevo_journal.json"
    journal_path.parent.mkdir()
    payload = {
        "relevo_id": "fixture-relevo",
        "phase_a_ts": "2026-12-13T10:00:00+00:00",
        "state": state,
        "active_ts": "2026-12-13T10:01:00+00:00",
    }
    real_replace = module.os.replace

    def failing_replace(source: str | bytes, target: str | bytes) -> None:
        if fault_point == "before":
            raise OSError("fault before journal replace")
        real_replace(source, target)
        raise OSError("fault after journal replace")

    monkeypatch.setattr(module.os, "replace", failing_replace)
    with pytest.raises(OSError):
        module._write_journal(journal_path, payload)
    monkeypatch.setattr(module.os, "replace", real_replace)
    module._write_journal(journal_path, payload)
    first = journal_path.read_bytes()
    module._write_journal(journal_path, payload)
    assert journal_path.read_bytes() == first
    assert module._read_journal(tmp_path / "flight")["state"] == state
    assert not journal_path.with_name("relevo_journal.json.tmp").exists()


@pytest.mark.parametrize("invalid_kind", ["mismatch", "empty"])
def test_apply_phase_a_rejects_real_arranque_rc_without_writing(
    tmp_path: Path, invalid_kind: str
) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    if invalid_kind == "mismatch":
        package.write_text(
            package.read_text(encoding="utf-8").replace(
                "3. Objetivo propio:", "3. Objetivo roto:", 1
            ),
            encoding="utf-8",
        )
        expected_rc = 1
    else:
        package.write_text("", encoding="utf-8")
        expected_rc = 2
    before = {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    }

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    assert result.returncode != 0
    assert f"PARIDAD ARRANQUE: rc {expected_rc}" in result.stdout
    assert {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    } == before


@pytest.mark.parametrize("invalid_kind", ["valid", "empty"])
def test_rehearsal_prints_real_arranque_rc_and_continues(
    tmp_path: Path, invalid_kind: str
) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    if invalid_kind == "empty":
        package.write_text("", encoding="utf-8")
        expected_rc = 2
    else:
        expected_rc = 0

    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--out-code",
        OUT_CODE,
        "--out-thread",
        OUT_THREAD,
        "--in-code",
        IN_CODE,
        "--in-thread",
        REAL_IN_THREAD,
        "--package",
        str(package.relative_to(fl_dir)),
        "--handoff",
        str(handoff),
        "--rehearsal",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"PARIDAD ARRANQUE: rc {expected_rc}" in result.stdout


def test_phase_a_direct_still_has_no_cli_package_requirements(tmp_path: Path) -> None:
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    args = _make_phase_a_args()
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    assert not hasattr(args, "handoff")
    assert not hasattr(args, "arranque")

    module.phase_a(fl_dir, args, backups_dir, "TEST")


def test_apply_phase_a_rejects_missing_handoff_without_writing(tmp_path: Path) -> None:
    fl_dir, package, _handoff = _make_relevo_fixtures(tmp_path)
    before = {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    }

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups")

    assert result.returncode != 0
    assert "HANDOFF: handoff no declarado" in result.stdout
    assert {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    } == before


def test_apply_phase_a_rejects_handoff_without_signed_state_citation(
    tmp_path: Path,
) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    handoff.write_text("sin la referencia requerida\n", encoding="utf-8")
    before = {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    }

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    assert result.returncode != 0
    assert "HANDOFF: no cita diseno/ESTADO_RELEVO_VIGENTE.json" in result.stdout
    assert {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    } == before


def test_validar_paquete_rechaza_handoff_con_texto_libre(tmp_path: Path) -> None:
    """232p: a canonical handoff cannot carry an operator-added rule."""
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    handoff.write_text(
        handoff.read_text(encoding="utf-8") + "\nRegla libre no declarada.\n",
        encoding="utf-8",
    )
    before = {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    }

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    assert result.returncode != 0
    assert "HANDOFF: no es el render canonico" in result.stdout
    assert "COMANDO HANDOFF CORRECTO:" in result.stdout
    assert {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    } == before


def test_comando_handoff_correcto_es_ejecutable_sin_backslash_ni_ampersand(
    tmp_path: Path,
) -> None:
    """232p: the printed fix command runs as-is in PowerShell and in Bash.

    `shlex.join` quotes Windows paths with single quotes, which PowerShell
    refuses to invoke without a leading `&`; Bash in turn rejects a leading
    `&` as a syntax error. Measured 2026-12-17 (CO-340): neither shell can
    run the other's safe form unmodified. The fix drops backslashes (Windows
    accepts forward slashes) and only quotes the arguments, never the
    executable token, which both shells accept directly.
    """
    module = _load_module()
    handoff_command = [
        "C:\\PythonRuntime\\python.exe",
        "C:\\motor\\scripts\\flight\\render_latido.py",
        "--handoff",
        "--fl-dir",
        "C:\\flight\\vuelo-fixture",
    ]

    line = module._format_handoff_command(handoff_command)

    assert "\\" not in line
    assert not line.startswith("&")
    assert not line.startswith('"')
    command_head, rest = line.split(" ", 1)
    assert command_head == "C:/PythonRuntime/python.exe"
    for value in (
        "C:/motor/scripts/flight/render_latido.py",
        "--handoff",
        "--fl-dir",
        "C:/flight/vuelo-fixture",
    ):
        assert f'"{value}"' in rest


def test_comando_handoff_correcto_regenera_el_render_canonico(tmp_path: Path) -> None:
    """232p: the printed fix command, parsed back, reproduces the canonical bytes."""
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    handoff.write_text(
        handoff.read_text(encoding="utf-8") + "\nRegla libre no declarada.\n",
        encoding="utf-8",
    )

    rejection = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)
    line = next(
        row
        for row in rejection.stdout.splitlines()
        if row.startswith("COMANDO HANDOFF CORRECTO:")
    ).removeprefix("COMANDO HANDOFF CORRECTO: ")

    regenerated = tmp_path / "HANDOFF_regenerado.md"
    argv = [*shlex.split(line), "--out", str(regenerated)]
    result = subprocess.run(argv, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert regenerated.read_bytes() == render_handoff_template(
        fl_dir, IN_CODE, MOTOR_ROOT, sys.executable
    )[1].encode("utf-8")


def test_apply_phase_a_rejects_corrupt_signed_state_without_writing(
    tmp_path: Path,
) -> None:
    fl_dir, package, handoff = _make_relevo_fixtures(tmp_path)
    state = fl_dir / "diseno" / "ESTADO_RELEVO_VIGENTE.json"
    state.write_bytes(state.read_bytes().replace(b'"sha_estado"', b'"sha_estadq"', 1))
    before = {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    }

    result = _apply_phase_a(fl_dir, package, tmp_path / "backups", handoff=handoff)

    assert result.returncode != 0
    assert "ESTADO FIRMADO: rc " in result.stdout
    assert "RECHAZO: ESTADO FIRMADO rc " in result.stdout
    assert {
        name: (fl_dir / name).read_bytes()
        for name in ("flight_roster.json", "session_registry.json")
    } == before


def test_phase_actions_require_actor_thread_before_any_write(tmp_path: Path) -> None:
    """Actor actions reject a missing or blank actor_thread before mutation.

    Before: isolated fixtures are intact and argument objects omit or blank the
        actor_thread attribute.
    During: invoke phase A, phase B, and rollback through their public APIs.
    After: every action raises RotationRejectedError without changing the three
        rotation artifacts or creating a relevo marker.
    """
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    base = _make_phase_a_args()
    no_attribute = type(
        "NoActorThread",
        (),
        {
            key: value
            for key, value in base.__class__.__dict__.items()
            if not key.startswith("__") and key != "actor_thread"
        },
    )()
    cases = [
        no_attribute,
        _make_phase_a_args(actor_thread=""),
        _make_phase_a_args(actor_thread="   "),
    ]
    for args in cases:
        before = {name: (fl_dir / name).read_bytes() for name in FILES}
        with pytest.raises(module.RotationRejectedError):
            module.phase_a(fl_dir, args, backups_dir, "TEST")
        with pytest.raises(module.RotationRejectedError):
            module.phase_b(fl_dir, args, "TEST")
        with pytest.raises(module.RotationRejectedError):
            module.rollback(fl_dir, args, "TEST")
        assert {name: (fl_dir / name).read_bytes() for name in FILES} == before


def test_phase_a_pre_guard_uses_real_supervisor_identity(tmp_path: Path) -> None:
    """PRE-A rejects a non-supervisor actor thread without mutating fixtures.

    Before: the real checker fixture names mcp:supervisor-thread as supervisor.
    During: phase A runs with a different actor_thread and invokes the checker.
    After: the checker rejection is surfaced and all rotation bytes remain equal.
    """
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    args = _make_phase_a_args(actor_thread="mcp:not-the-supervisor")
    before = {name: (fl_dir / name).read_bytes() for name in FILES}

    with pytest.raises(module.RotationRejectedError, match="PRE-A"):
        module.phase_a(fl_dir, args, backups_dir, "TEST")

    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert not module._coordination.resolve_coordination_paths(
        fl_dir
    ).relevo_lock.exists()


def test_phase_a_records_actor_and_phase_b_crosses_journal_and_ack(
    tmp_path: Path,
) -> None:
    """A records actor identity and B rejects a mismatched ACK before writing.

    Before: a real temporary roster and registry accept the supervisor actor.
    During: phase A records identity, then B receives an ACK naming another actor.
    After: the journal and ledger expose A's identity and B rejects without edits.
    """
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    args = _make_phase_a_args()
    module.phase_a(fl_dir, args, backups_dir, "TEST")
    journal = module._read_journal(fl_dir)
    assert journal["actor_thread"] == args.actor_thread
    assert journal["actor_code"] == "TEST"
    records = [
        json.loads(line)
        for line in (fl_dir / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    actor_record = next(row for row in records if row["change"] == "actor_identity")
    assert actor_record["actor_thread"] == args.actor_thread
    assert actor_record["actor_code"] == "TEST"

    before_actor_mismatch = {name: (fl_dir / name).read_bytes() for name in FILES}
    args.actor_thread = "mcp:foreign-actor"
    with pytest.raises(module.RotationRejectedError, match="actor"):
        module.phase_b(fl_dir, args, "TEST")
    assert {
        name: (fl_dir / name).read_bytes() for name in FILES
    } == before_actor_mismatch
    args.actor_thread = "mcp:supervisor-thread"

    receipt = fl_dir / "diseno" / f"RECIBO_ACK_{args.in_code}.json"
    _write_json(
        receipt,
        {
            "relevo_id": journal["relevo_id"],
            "out_code": args.out_code,
            "out_thread": args.out_thread,
            "in_code": args.in_code,
            "in_thread": args.in_thread,
            "ack_ts": journal["phase_a_ts"],
            "nonce": "actor-cross-test",
            "by": "SUP-1",
            "actor_thread": "mcp:foreign-actor",
            "actor_code": "FOREIGN",
        },
    )
    args.ack_receipt = str(receipt)
    before = {name: (fl_dir / name).read_bytes() for name in FILES}
    before_journal = (fl_dir / "relevo_journal.json").read_bytes()
    with pytest.raises(module.RotationRejectedError, match="actor"):
        module.phase_b(fl_dir, args, "TEST")
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert (fl_dir / "relevo_journal.json").read_bytes() == before_journal


@pytest.mark.parametrize(
    "actor_fields",
    [{}, {"actor_thread": "mcp:supervisor-thread"}],
    ids=["missing-both", "missing-actor-code"],
)
def test_phase_b_rejects_ack_without_complete_actor_identity(
    tmp_path: Path, actor_fields: dict[str, str]
) -> None:
    """B rejects ACKs missing either recorded actor identity field.

    Before: phase A has recorded the supervisor actor in an isolated fixture.
    During: write an ACK with no actor fields or only actor_thread, then run B.
    After: B raises the specific fail-closed error before changing any bytes.
    """
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    args = _make_phase_a_args()
    module.phase_a(fl_dir, args, backups_dir, "TEST")
    journal = module._read_journal(fl_dir)
    receipt = fl_dir / "diseno" / f"RECIBO_ACK_{args.in_code}.json"
    payload = {
        "relevo_id": journal["relevo_id"],
        "out_code": args.out_code,
        "out_thread": args.out_thread,
        "in_code": args.in_code,
        "in_thread": args.in_thread,
        "ack_ts": journal["phase_a_ts"],
        "nonce": "missing-actor-test",
        "by": "SUP-1",
        **actor_fields,
    }
    _write_json(receipt, payload)
    args.ack_receipt = str(receipt)
    before = {name: (fl_dir / name).read_bytes() for name in FILES}
    with pytest.raises(
        module.RotationRejectedError, match="ACK sin identidad de actor"
    ):
        module.phase_b(fl_dir, args, "TEST")
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before


def test_main_requires_actor_thread_and_rejects_freeform_approved_by(
    tmp_path: Path,
) -> None:
    """CLI authority flags reject omission and free-form approval text.

    Before: a valid temporary fixture is available for a rehearsal command.
    During: invoke the real CLI once without actor_thread and once with prose.
    After: argparse rejects the missing actor and validation rejects the prose.
    """
    fl_dir = _make_fixtures(tmp_path)
    common = [
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--approved-by",
        "order:fixture#anchor",
        "--rehearsal",
    ]
    missing_actor = _run_cli(*common, inject_defaults=False)
    assert missing_actor.returncode == 2
    assert "actor-thread" in missing_actor.stderr

    freeform = _run_cli(
        *common,
        "--actor-thread",
        "mcp:supervisor-thread",
        "--approved-by",
        "supervisora por contexto",
    )
    assert freeform.returncode == 3
    assert "approved-by" in freeform.stdout + freeform.stderr

    missing_order = _run_cli(
        *common,
        "--actor-thread",
        "mcp:supervisor-thread",
        "--approved-by",
        "order:missing#anchor",
    )
    assert missing_order.returncode == 3
    assert "source inexistente" in missing_order.stdout + missing_order.stderr


@pytest.mark.parametrize(
    "approved_by",
    [
        "user-msg:not-a-uuid",
        "user-msg:33333333-3333-3333-3333-333333333333",
        "user-msg:22222222-2222-2222-2222-222222222222",
    ],
    ids=["bad-format", "message-missing", "not-user"],
)
def test_main_approved_by_user_msg_rejects_invalid_real_store_authority(
    tmp_path: Path, monkeypatch, approved_by: str
) -> None:
    """The real rotator rejects invalid user-msg approval authority.

    Before: a temporary flight and real projection store contain one user and
        one assistant message.
    During: run rehearsal with malformed, missing, or non-user approval.
    After: every invalid authority returns the rotator's validation rejection.
    """
    database = tmp_path / "statev2.sqlite"
    _create_user_approval_store(database)
    monkeypatch.setenv("T3_STATE_DB", str(database))
    fl_dir = _make_fixtures(tmp_path)
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--rehearsal",
        "--approved-by",
        approved_by,
    )
    assert result.returncode == 3
    assert "approved-by" in result.stdout + result.stderr


def test_main_approved_by_user_msg_accepts_existing_user_message(
    tmp_path: Path, monkeypatch
) -> None:
    """The real rotator accepts an existing user-created approval message.

    Before: a real temporary projection contains the approved user message.
    During: run the CLI rehearsal through --approved-by user-msg:<UUID36>.
    After: the rehearsal succeeds without mutating the real flight fixture.
    """
    database = tmp_path / "statev2.sqlite"
    _create_user_approval_store(database)
    monkeypatch.setenv("T3_STATE_DB", str(database))
    fl_dir = _make_fixtures(tmp_path)
    before = {name: (fl_dir / name).read_bytes() for name in FILES}
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--rehearsal",
        "--approved-by",
        "user-msg:11111111-2222-3333-4444-555555555555",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before


def test_phase_a_pre_guard_isolates_supervisor_role_from_orquestador(
    tmp_path: Path,
) -> None:
    """PRE-A rejects the orquestador thread, isolating the supervisor role.

    Before: the fixture names mcp:supervisor-thread as supervisor and OUT_THREAD
        as the orquestador.
    During: phase A runs with the orquestador's thread as actor_thread.
    After: the supervisor-role guard rejects before changing any fixture bytes.
    """
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    args = _make_phase_a_args(actor_thread=OUT_THREAD)
    before = {name: (fl_dir / name).read_bytes() for name in FILES}

    with pytest.raises(module.RotationRejectedError, match="PRE-A"):
        module.phase_a(fl_dir, args, backups_dir, "TEST")

    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before


@pytest.mark.parametrize(
    "missing",
    [
        "--out-code",
        "--out-thread",
        "--in-code",
        "--in-thread",
        "--slot",
        "--package",
        "--actor",
    ],
)
@pytest.mark.parametrize(
    "mode",
    [("--rehearsal",), ("--apply-phase", "A"), ("--apply-phase", "B"), ("--rollback",)],
)
def test_586a_missing_identity_flag_is_rejected_in_every_mode(
    tmp_path: Path, missing: str, mode: tuple[str, ...]
) -> None:
    """Reject every missing identity flag before opening rotation artifacts.

    Before: a valid isolated flight fixture and a complete CLI identity are
        available, except for the parameterized flag.
    During: invoke each supported mode with exactly one identity flag removed.
    After: argparse returns rc 2, names only that flag, and leaves files and
        the backups directory untouched.
    """
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    before = {name: (fl_dir / name).read_bytes() for name in FILES}
    args = [
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--actor-thread",
        "mcp:supervisor-thread",
        "--approved-by",
        "order:fixture#anchor",
        "--out-code",
        OUT_CODE,
        "--out-thread",
        OUT_THREAD,
        "--in-code",
        IN_CODE,
        "--in-thread",
        IN_THREAD,
        "--slot",
        "coordinadora-11",
        "--package",
        "diseno/ARRANQUE_CO-11_20261030.md",
        "--actor",
        "SUP-1",
        *mode,
    ]
    index = args.index(missing)
    del args[index : index + 2]

    result = _run_cli(*args, inject_defaults=False)

    assert result.returncode == 2
    required = result.stderr.split("the following arguments are required: ", 1)[1]
    required = required.splitlines()[0]
    assert {item.strip() for item in required.split(",")} == {missing}
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert not backups_dir.exists()


@pytest.mark.parametrize("mode", [("--rehearsal",), ("--apply-phase", "A")])
def test_586a_actor_other_than_supervisor_is_rejected_without_writing(
    tmp_path: Path, mode: tuple[str, ...]
) -> None:
    """Reject an actor that is not the supervisor recorded in the roster.

    Before: a valid fixture identifies SUP-1 as its active supervisor.
    During: run rehearsal or phase A as the outgoing coordinator.
    After: rc 3 identifies both session codes and no flight or backup artifact
        changes.
    """
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    before = {name: (fl_dir / name).read_bytes() for name in FILES}
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--actor",
        OUT_CODE,
        "--in-thread",
        REAL_IN_THREAD,
        *mode,
    )

    assert result.returncode == 3
    assert "'CO-10'" in result.stderr
    assert "'SUP-1'" in result.stderr
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert not backups_dir.exists()


@pytest.mark.parametrize(
    "form, fixture_kwargs",
    [
        ("sin-supervisor", {"omit_supervisor": True}),
        ("supervisor-no-dict", {"supervisor_override": "no-es-un-dict"}),
        (
            "session-code-vacio",
            {
                "supervisor_override": {
                    "threadId": "mcp:supervisor-thread",
                    "session_code": "",
                }
            },
        ),
        ("roster-roto", {}),
    ],
)
@pytest.mark.parametrize("mode", [("--rehearsal",), ("--apply-phase", "A")])
def test_586a_unreadable_supervisor_is_rejected_without_writing(
    tmp_path: Path,
    form: str,
    fixture_kwargs: dict[str, object],
    mode: tuple[str, ...],
) -> None:
    """Reject missing or malformed supervisor roster data without writes.

    Before: the fixture uses one parameterized unreadable supervisor shape.
    During: optionally corrupt the roster and run rehearsal or phase A.
    After: rc 3 reports an illegible supervisor and preserves all flight bytes
        and the absent backups directory.
    """
    fl_dir = _make_fixtures(tmp_path, **fixture_kwargs)
    if form == "roster-roto":
        (fl_dir / "flight_roster.json").write_bytes(b"{")
    backups_dir = tmp_path / "backups"
    before = {name: (fl_dir / name).read_bytes() for name in FILES}
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(backups_dir),
        "--in-thread",
        REAL_IN_THREAD,
        *mode,
    )

    assert result.returncode == 3
    assert "supervisora ilegible" in result.stderr
    assert {name: (fl_dir / name).read_bytes() for name in FILES} == before
    assert not backups_dir.exists()


def test_586a_rehearsal_ledger_is_signed_by_the_roster_supervisor(
    tmp_path: Path,
) -> None:
    """Record every rehearsal ledger entry under the roster supervisor code.

    Before: the isolated fixture names SUP-7 as its supervisor.
    During: execute the rehearsal with actor SUP-7 and inspect its temporary
        copied flight ledger.
    After: the rehearsal succeeds and every ledger entry is signed by SUP-7.
    """
    fl_dir = _make_fixtures(
        tmp_path,
        supervisor_override={
            "threadId": "mcp:supervisor-thread",
            "session_code": "SUP-7",
            "since": "2026-10-28T10:00:00+00:00",
            "set_by": "fixture",
            "predecessor_threadId": None,
            "version": 1,
            "status": "active",
            "approved_by": "fixture",
        },
    )
    registry_path = fl_dir / "session_registry.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    supervisor_session = next(
        session for session in registry["sessions"] if session["code"] == "SUP-1"
    )
    supervisor_session["code"] = "SUP-7"
    _write_json(registry_path, registry)
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--actor",
        "SUP-7",
        "--rehearsal",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    tmp_line = next(
        line for line in result.stdout.splitlines() if line.startswith("tmp ")
    )
    rehearsal_dir = Path(tmp_line[4:].strip())
    entries = [
        json.loads(line)
        for line in (rehearsal_dir / "fl" / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line
    ]
    assert entries
    assert {entry["by"] for entry in entries} == {"SUP-7"}


@pytest.mark.parametrize(
    "mode", [("--apply-phase", "A"), ("--apply-phase", "B"), ("--rollback",)]
)
def test_586a_rehearsal_marker_is_rejected_outside_rehearsal(
    tmp_path: Path, mode: tuple[str, ...]
) -> None:
    """Reject the exact rehearsal marker in live modes.

    Before: a valid fixture is ready with the rehearsal marker as in-thread.
    During: invoke phase A, phase B, or rollback.
    After: every live mode returns rc 1 with the rehearsal-marker diagnostic.
    """
    fl_dir = _make_fixtures(tmp_path)
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--in-thread",
        IN_THREAD,
        *mode,
    )

    assert result.returncode == 1
    assert "es el marcador de ensayo" in result.stdout + result.stderr


@pytest.mark.parametrize(
    "mode", [("--apply-phase", "A"), ("--apply-phase", "B"), ("--rollback",)]
)
def test_586a_real_thread_ending_in_c011_is_not_the_marker(
    tmp_path: Path, mode: tuple[str, ...]
) -> None:
    """Allow a real thread ending in c011 past the marker check.

    Before: a valid fixture is ready with a distinct real thread ending in
        c011.
    During: invoke phase A, phase B, or rollback with that thread identity.
    After: the marker diagnostic is absent; phase A reaches parity output and
        later modes reach their journal validation.
    """
    fl_dir = _make_fixtures(tmp_path)
    result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups"),
        "--in-thread",
        "mcp:11111111-2222-3333-4444-55555555c011",
        *mode,
    )

    output = result.stdout + result.stderr
    assert "es el marcador de ensayo" not in output
    if mode == ("--apply-phase", "A"):
        assert "PARIDAD ARRANQUE:" in result.stdout
    else:
        assert "journal de relevo ausente" in result.stderr


@pytest.mark.parametrize("phase_zone", ["same", "+05:30", "-08:00"])
def test_586b_valid_t3_ack_records_message_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase_zone: str
) -> None:
    """Accept a valid entrant send for equivalent UTC phase-A offsets.

    Before: an isolated real-thread phase-A fixture has a valid ACK receipt.
    During: rewrite only the journal zone, add a qualifying T3 message, and
        run live phase B in a subprocess.
    After: rc 0 reaches B_DONE and records the inserted message id.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    original = datetime.fromisoformat(journal["phase_a_ts"])
    if phase_zone == "same":
        phase_a_ts = journal["phase_a_ts"]
    else:
        hours = 5.5 if phase_zone == "+05:30" else -8
        phase_a_ts = original.astimezone(timezone(timedelta(hours=hours))).isoformat(
            timespec="seconds"
        )
    journal = _rewrite_586b_phase_a(fl_dir, journal, phase_a_ts)

    db_path = tmp_path / "t3-valid.sqlite"
    connection = _new_586b_store(db_path)
    try:
        updated_at = _utc_z_586b(datetime.now(timezone.utc).isoformat())
        _add_586b_thread(connection, "mcp:receiver", updated_at)
        _add_586b_message(
            connection,
            message_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            thread_id="mcp:receiver",
            created_at=_utc_z_586b(phase_a_ts, 10),
            sender_thread_id=REAL_IN_THREAD,
            text="ACK CO-11: fase B lista",
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    stored = json.loads((fl_dir / "relevo_journal.json").read_text())
    assert stored["state"] == "B_DONE"
    assert stored["ack_message_id"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def test_586b_missing_t3_ack_rejects_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject phase B when T3 has no qualifying entrant send.

    Before: the real-thread fixture has a current receiver thread but no ACK
        message in its synthetic T3 projection.
    During: run live phase B without the override flag and capture the files.
    After: rc 3 names T3 and the entrant code while every flight file matches.
    """
    fl_dir, _journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / "t3-empty.sqlite"
    connection = _new_586b_store(db_path)
    try:
        _add_586b_thread(
            connection,
            "mcp:receiver",
            _utc_z_586b(datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    before = _snapshot_586b_files(fl_dir)

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 3
    assert "no consta en T3" in result.stderr
    assert "CO-11" in result.stderr
    assert _snapshot_586b_files(fl_dir) == before


@pytest.mark.parametrize("case", ["third", "self"])
def test_586b_only_entrant_sender_to_other_thread_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Count only the entrant as sender and exclude one invalid sender case.

    Before: the projection has one message carrying the entrant thread in its
        payload, but either a third-party sender or the entrant's own thread.
    During: run phase B against that single-message synthetic store.
    After: rc 3 rejects the ACK and leaves the fixture unchanged.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / "t3-senders.sqlite"
    connection = _new_586b_store(db_path)
    try:
        updated_at = _utc_z_586b(datetime.now(timezone.utc).isoformat())
        _add_586b_thread(connection, "mcp:receiver", updated_at)
        _add_586b_thread(connection, REAL_IN_THREAD, updated_at)
        thread_id = "mcp:receiver" if case == "third" else REAL_IN_THREAD
        sender_thread_id = "mcp:third-party" if case == "third" else REAL_IN_THREAD
        text = (
            f"CO-11 {REAL_IN_THREAD} tercero"
            if case == "third"
            else "CO-11 respuesta propia"
        )
        _add_586b_message(
            connection,
            message_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            thread_id=thread_id,
            created_at=_utc_z_586b(journal["phase_a_ts"], 10),
            sender_thread_id=sender_thread_id,
            text=text,
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    before = _snapshot_586b_files(fl_dir)

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 3
    assert "no consta en T3" in result.stderr
    assert _snapshot_586b_files(fl_dir) == before


def test_586b_entrant_send_to_non_executor_thread_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accept an entrant send whose receiver is not the executing thread.

    Before: a valid entrant message targets ``mcp:other-receiver`` rather than
        the actor thread running the phase-B CLI.
    During: query the synthetic projection through the subprocess CLI.
    After: rc 0 completes B and records the message id.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / "t3-other-receiver.sqlite"
    connection = _new_586b_store(db_path)
    try:
        _add_586b_thread(
            connection,
            "mcp:other-receiver",
            _utc_z_586b(datetime.now(timezone.utc).isoformat()),
        )
        _add_586b_message(
            connection,
            message_id="dddddddd-dddd-dddd-dddd-dddddddddddd",
            thread_id="mcp:other-receiver",
            created_at=_utc_z_586b(journal["phase_a_ts"], 10),
            sender_thread_id=REAL_IN_THREAD,
            text="CO-11 envio a cualquier hilo",
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    stored = json.loads((fl_dir / "relevo_journal.json").read_text())
    assert stored["ack_message_id"] == "dddddddd-dddd-dddd-dddd-dddddddddddd"


@pytest.mark.parametrize("case", ["before", "after"])
def test_586b_t3_ack_window_is_closed_at_both_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Reject messages before A and more than 900.5 seconds after A.

    Before: the fixture journal can be shifted to make either boundary case
        representable while keeping the receipt within its ACK window.
    During: add one otherwise-valid entrant message at the selected boundary.
    After: rc 3 reports no T3 ACK and no flight file changes.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    if case == "before":
        phase_a_ts = _shift_586b(journal["phase_a_ts"], 0)
        message_offset = -30
    else:
        phase_a_ts = _shift_586b(journal["phase_a_ts"], -1200)
        message_offset = 900.5
    journal = _rewrite_586b_phase_a(fl_dir, journal, phase_a_ts)

    db_path = tmp_path / f"t3-window-{case}.sqlite"
    connection = _new_586b_store(db_path)
    try:
        _add_586b_thread(
            connection,
            "mcp:receiver",
            _utc_z_586b(datetime.now(timezone.utc).isoformat()),
        )
        _add_586b_message(
            connection,
            message_id="eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
            thread_id="mcp:receiver",
            created_at=_utc_z_586b(phase_a_ts, message_offset),
            sender_thread_id=REAL_IN_THREAD,
            text="CO-11 boundary",
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    before = _snapshot_586b_files(fl_dir)

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 3
    assert "no consta en T3" in result.stderr
    assert _snapshot_586b_files(fl_dir) == before


@pytest.mark.parametrize(
    "text",
    ["sin codigo", "CO-11-1", "CO-110", "XCO-11"],
)
def test_586b_code_match_requires_an_integer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Reject text where CO-11 is absent or embedded in a larger token.

    Before: the synthetic message otherwise satisfies sender, receiver, author,
        and time requirements.
    During: vary only its text and launch the live B subprocess.
    After: rc 3 rejects every non-whole-code form without writing the flight.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / "t3-code.sqlite"
    connection = _new_586b_store(db_path)
    try:
        _add_586b_thread(
            connection,
            "mcp:receiver",
            _utc_z_586b(datetime.now(timezone.utc).isoformat()),
        )
        _add_586b_message(
            connection,
            message_id="ffffffff-ffff-ffff-ffff-ffffffffffff",
            thread_id="mcp:receiver",
            created_at=_utc_z_586b(journal["phase_a_ts"], 10),
            sender_thread_id=REAL_IN_THREAD,
            text=text,
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    before = _snapshot_586b_files(fl_dir)

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 3
    assert "no consta en T3" in result.stderr
    assert _snapshot_586b_files(fl_dir) == before


def test_586b_user_created_message_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject a matching message whose payload says it was created by a user.

    Before: the only message has the entrant sender, receiver, code, and time,
        but ``createdBy`` is ``user``.
    During: execute the real phase-B CLI against the isolated store.
    After: rc 3 rejects the message and preserves every flight artifact.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / "t3-user-message.sqlite"
    connection = _new_586b_store(db_path)
    try:
        _add_586b_thread(
            connection,
            "mcp:receiver",
            _utc_z_586b(datetime.now(timezone.utc).isoformat()),
        )
        _add_586b_message(
            connection,
            message_id="12121212-1212-1212-1212-121212121212",
            thread_id="mcp:receiver",
            created_at=_utc_z_586b(journal["phase_a_ts"], 10),
            sender_thread_id=REAL_IN_THREAD,
            text="CO-11 user message",
            created_by="user",
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    before = _snapshot_586b_files(fl_dir)

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 3
    assert "no consta en T3" in result.stderr
    assert _snapshot_586b_files(fl_dir) == before


@pytest.mark.parametrize("with_override", [False, True])
def test_586b_in_thread_must_match_journal_even_with_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_override: bool
) -> None:
    """Reject an in-thread identity that differs from the durable journal.

    Before: the roster and T3 contain a valid message for the real entrant,
        while the journal is intentionally rewritten to another entrant thread.
    During: invoke B with and without ``--ack-sin-t3``.
    After: both modes return rc 3 with the identity cause and write nothing.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / "t3-thread-mismatch.sqlite"
    connection = _new_586b_store(db_path)
    try:
        _add_586b_thread(
            connection,
            "mcp:receiver",
            _utc_z_586b(datetime.now(timezone.utc).isoformat()),
        )
        _add_586b_message(
            connection,
            message_id="13131313-1313-1313-1313-131313131313",
            thread_id="mcp:receiver",
            created_at=_utc_z_586b(journal["phase_a_ts"], 10),
            sender_thread_id=REAL_IN_THREAD,
            text="CO-11 valido",
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    journal["in_thread"] = "mcp:other-entrant"
    _write_json(fl_dir / "relevo_journal.json", journal)
    before = _snapshot_586b_files(fl_dir)
    extras = ("--ack-sin-t3", "motivo") if with_override else ()
    result = _run_586b_b(fl_dir, tmp_path, *extras)

    assert result.returncode == 3
    assert "no es la entrante del diario" in result.stderr
    assert _snapshot_586b_files(fl_dir) == before


def _write_586b_schema_missing_column(path: Path) -> None:
    """Create a projection whose message table omits ``payload_json``.

    Before: ``path`` is unused in the isolated temporary directory.
    During: create both projection tables while deliberately removing one
        required message column.
    After: the verifier opens the file but reports schema-missing-column.
    """
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT,
                thread_id TEXT,
                created_at TEXT,
                updated_at TEXT,
                streaming INTEGER
            );
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT,
                created_at TEXT,
                updated_at TEXT,
                deleted_at TEXT
            );
            """
        )
        connection.commit()
    finally:
        connection.close()


def _write_586b_read_corrupt_store(path: Path) -> None:
    """Create a multi-page store and corrupt every page after page one.

    Before: ``path`` is unused in the isolated temporary directory.
    During: create the canonical schema, force several data pages, read the
        page size, and overwrite all bytes from the second page with 0xff.
    After: opening and schema checks can proceed far enough for the data query
        to expose a named store-read-error.
    """
    _create_user_approval_store(path)
    connection = sqlite3.connect(path)
    try:
        connection.executemany(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    f"{index:08d}-aaaa-bbbb-cccc-{index:012d}",
                    "mcp:receiver",
                    "2026-12-25T10:00:00.123Z",
                    "2026-12-25T10:00:00.123Z",
                    0,
                    json.dumps(
                        {
                            "createdBy": "agent",
                            "creationSource": "web",
                            "senderThreadId": REAL_IN_THREAD,
                            "text": "CO-11 " + ("x" * 5000),
                        }
                    ),
                )
                for index in range(20)
            ],
        )
        connection.commit()
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
    finally:
        connection.close()
    raw = bytearray(path.read_bytes())
    assert len(raw) > page_size
    raw[page_size:] = b"\xff" * (len(raw) - page_size)
    path.write_bytes(raw)


@pytest.mark.parametrize(
    "store_kind, expected_cause",
    [
        ("missing", "store-missing"),
        ("schema", "schema-missing-column"),
        ("corrupt", "store-corrupt"),
        ("read", "store-read-error"),
    ],
)
def test_586b_unreadable_t3_store_rejects_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store_kind: str,
    expected_cause: str,
) -> None:
    """Reject absent, incomplete, corrupt, and unreadable T3 stores.

    Before: each case has the same valid phase-A flight and a distinct named
        infrastructure failure in its synthetic T3 state path.
    During: run live phase B without the explicit T3 override.
    After: rc 3 includes the expected cause and the flight bytes are unchanged.
    """
    fl_dir, _journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / f"t3-{store_kind}.sqlite"
    if store_kind == "schema":
        _write_586b_schema_missing_column(db_path)
    elif store_kind == "corrupt":
        db_path.write_bytes(b"not a sqlite database " * 400)
    elif store_kind == "read":
        _write_586b_read_corrupt_store(db_path)
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    before = _snapshot_586b_files(fl_dir)

    result = _run_586b_b(fl_dir, tmp_path)

    assert result.returncode == 3
    assert expected_cause in result.stderr
    assert _snapshot_586b_files(fl_dir) == before


@pytest.mark.parametrize("store_kind", ["missing", "empty", "valid"])
def test_586b_ack_without_t3_override_is_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_kind: str
) -> None:
    """Persist override causes, while a valid message keeps normal evidence.

    Before: phase A and its receipt are ready; the store is missing, empty, or
        contains one valid entrant message.
    During: run B with a non-empty ``--ack-sin-t3`` motive.
    After: rc 0 persists exactly the applicable journal and ledger evidence.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / f"t3-override-{store_kind}.sqlite"
    if store_kind in {"empty", "valid"}:
        connection = _new_586b_store(db_path)
        try:
            _add_586b_thread(
                connection,
                "mcp:receiver",
                _utc_z_586b(datetime.now(timezone.utc).isoformat()),
            )
            if store_kind == "valid":
                _add_586b_message(
                    connection,
                    message_id="14141414-1414-1414-1414-141414141414",
                    thread_id="mcp:receiver",
                    created_at=_utc_z_586b(journal["phase_a_ts"], 10),
                    sender_thread_id=REAL_IN_THREAD,
                    text="CO-11 valido",
                )
            connection.commit()
        finally:
            connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db_path))
    motive = "motivo de prueba"

    result = _run_586b_b(fl_dir, tmp_path, "--ack-sin-t3", motive)

    assert result.returncode == 0, result.stdout + result.stderr
    stored = json.loads((fl_dir / "relevo_journal.json").read_text())
    lines = [
        json.loads(line)
        for line in (fl_dir / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    override_lines = [line for line in lines if line["change"] == "ack_sin_t3"]
    if store_kind == "valid":
        assert stored["ack_message_id"] == "14141414-1414-1414-1414-141414141414"
        assert "ack_sin_t3" not in stored
        assert not override_lines
    else:
        assert "ack_message_id" not in stored
        assert stored["ack_sin_t3"]["motivo"] == motive
        if store_kind == "missing":
            assert "store-missing" in stored["ack_sin_t3"]["causa"]
        else:
            assert "no consta en T3" in stored["ack_sin_t3"]["causa"]
        assert len(override_lines) == 1
        assert override_lines[0]["reason"] == motive
        assert stored["ack_sin_t3"]["causa"] in override_lines[0]["detail"]


@pytest.mark.parametrize("motive", ["", "  "])
def test_586b_empty_ack_override_motive_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, motive: str
) -> None:
    """Reject an empty override motive before changing the flight.

    Before: a valid phase-A fixture points at a missing T3 store.
    During: invoke B with an empty or whitespace-only override argument.
    After: argparse returns rc 2 and the flight snapshot is unchanged.
    """
    fl_dir, _journal = _prepare_586b_fixture(tmp_path)
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing.sqlite"))
    before = _snapshot_586b_files(fl_dir)

    result = _run_586b_b(fl_dir, tmp_path, "--ack-sin-t3", motive)

    assert result.returncode == 2
    assert _snapshot_586b_files(fl_dir) == before


@pytest.mark.parametrize("recovery", ["done", "intent", "override"])
def test_586b_repeated_phase_b_does_not_reread_t3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery: str
) -> None:
    """Replay B_DONE and active B_INTENT without needing a readable T3 store.

    Before: the first phase-B run completes normally, or with an explicit
        override for the recovery-ledger case.
    During: remove the T3 store, optionally restore B_INTENT with active_ts,
        and run the CLI again without any override flag.
    After: rc 0 reaches B_DONE; a missing override ledger entry is restored
        exactly once from the durable journal.
    """
    fl_dir, journal = _prepare_586b_fixture(tmp_path)
    db_path = tmp_path / "t3-first-run.sqlite"
    first_extras: tuple[str, ...]
    if recovery == "override":
        first_extras = ("--ack-sin-t3", "first motive")
        monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing-first.sqlite"))
    else:
        first_extras = ()
        connection = _new_586b_store(db_path)
        try:
            _add_586b_thread(
                connection,
                "mcp:receiver",
                _utc_z_586b(datetime.now(timezone.utc).isoformat()),
            )
            _add_586b_message(
                connection,
                message_id="15151515-1515-1515-1515-151515151515",
                thread_id="mcp:receiver",
                created_at=_utc_z_586b(journal["phase_a_ts"], 10),
                sender_thread_id=REAL_IN_THREAD,
                text="CO-11 valido",
            )
            connection.commit()
        finally:
            connection.close()
        monkeypatch.setenv("T3_STATE_DB", str(db_path))
    first = _run_586b_b(fl_dir, tmp_path, *first_extras)
    assert first.returncode == 0, first.stdout + first.stderr

    if recovery in {"intent", "override"}:
        current = json.loads((fl_dir / "relevo_journal.json").read_text())
        current["state"] = "B_INTENT"
        _write_json(fl_dir / "relevo_journal.json", current)
    if recovery == "override":
        log_path = fl_dir / "roster_changes.jsonl"
        kept = [
            line
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line and json.loads(line).get("change") != "ack_sin_t3"
        ]
        log_path.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing-second.sqlite"))

    second = _run_586b_b(fl_dir, tmp_path)

    assert second.returncode == 0, second.stdout + second.stderr
    stored = json.loads((fl_dir / "relevo_journal.json").read_text())
    assert stored["state"] == "B_DONE"
    if recovery == "override":
        entries = [
            json.loads(line)
            for line in (fl_dir / "roster_changes.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line
        ]
        assert len([entry for entry in entries if entry["change"] == "ack_sin_t3"]) == 1


def test_586b_rehearsal_and_rollback_skip_t3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep rehearsal and rollback independent of the T3 acknowledgement read.

    Before: rehearsal uses the untouched fixture marker, and rollback has a
        phase-A journal whose deadline is already expired.
    During: run each CLI mode while T3_STATE_DB points at a nonexistent file.
    After: rehearsal returns rc 0 and rollback returns rc 0 with RB_DONE.
    """
    rehearsal_root = tmp_path / "rehearsal-root"
    rehearsal_root.mkdir()
    rehearsal_dir = _make_fixtures(rehearsal_root)
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing-rehearsal.sqlite"))
    rehearsal = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(rehearsal_dir),
        "--backups-dir",
        str(tmp_path / "rehearsal-backups"),
        "--rehearsal",
    )
    assert rehearsal.returncode == 0, rehearsal.stdout + rehearsal.stderr

    rollback_root = tmp_path / "rollback-root"
    rollback_root.mkdir()
    rollback_dir, journal = _prepare_586b_fixture(rollback_root)
    journal["ack_deadline"] = "1970-01-01T00:00:00+00:00"
    _write_json(rollback_dir / "relevo_journal.json", journal)
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing-rollback.sqlite"))
    rollback_result = _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(rollback_dir),
        "--backups-dir",
        str(tmp_path / "rollback-backups"),
        "--in-thread",
        REAL_IN_THREAD,
        "--rollback",
    )

    assert rollback_result.returncode == 0, (
        rollback_result.stdout + rollback_result.stderr
    )
    stored = json.loads((rollback_dir / "relevo_journal.json").read_text())
    assert stored["state"] == "RB_DONE"


def _snapshot_586b_files(fl_dir: Path) -> dict[Path, bytes]:
    """Snapshot a flight tree while excluding every git administrative file.

    Before: ``fl_dir`` is an isolated flight fixture.
    During: read every regular file outside ``.git`` into a relative mapping.
    After: return bytes suitable for asserting that a rejected CLI did not
        write to the flight.
    """
    return {
        path.relative_to(fl_dir): path.read_bytes()
        for path in fl_dir.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(fl_dir).parts
    }


def _utc_z_586b(value: str, seconds: float = 0.0) -> str:
    """Format an aware timestamp as the millisecond UTC form stored by T3.

    Before: ``value`` is an ISO timestamp with an explicit timezone.
    During: convert it to UTC, add the requested offset, and retain three
        fractional digits followed by ``Z``.
    After: return a canonical T3 timestamp without changing any fixture file.
    """
    instant = datetime.fromisoformat(value).astimezone(timezone.utc)
    whole_seconds = int(seconds)
    micros = round((seconds - whole_seconds) * 1_000_000)
    shifted = instant + timedelta(seconds=whole_seconds, microseconds=micros)
    return shifted.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _shift_586b(value: str, seconds: float) -> str:
    """Shift a local journal timestamp while preserving its original offset.

    Before: ``value`` is a phase-A or receipt timestamp with an explicit
        non-UTC timezone offset.
    During: parse it, add the requested seconds, and serialize to whole
        seconds without converting the timezone.
    After: return a Python-3.10-compatible journal timestamp with its offset.
    """
    return (datetime.fromisoformat(value) + timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    )


def _add_586b_thread(
    connection: sqlite3.Connection, thread_id: str, updated_at: str
) -> None:
    """Insert or refresh one receiver thread in a synthetic T3 projection.

    Before: ``connection`` is the writable setup handle for a test-only store.
    During: add the receiver row with the supplied current-style update time.
    After: the query's recent-thread filter can consider messages in that
        thread.
    """
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
        (thread_id, updated_at, updated_at, None),
    )


def _add_586b_message(
    connection: sqlite3.Connection,
    *,
    message_id: str,
    thread_id: str,
    created_at: str,
    sender_thread_id: str,
    text: str,
    created_by: str = "agent",
) -> None:
    """Insert one synthetic projection message with the production payload.

    Before: the test store has the canonical messages table and its receiver
        thread already exists.
    During: serialize the four payload fields used by the T3 verifier and
        insert one message row.
    After: the message is available to the read-only CLI query after commit.
    """
    payload = {
        "createdBy": created_by,
        "creationSource": "web",
        "senderThreadId": sender_thread_id,
        "text": text,
    }
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
        (
            message_id,
            thread_id,
            created_at,
            created_at,
            0,
            json.dumps(payload),
        ),
    )


def _prepare_586b_fixture(tmp_path: Path) -> tuple[Path, dict]:
    """Prepare a real-thread phase-A fixture and its supervisor receipt.

    Before: ``tmp_path`` is an empty pytest-owned directory.
    During: move the entrant registry row to ``REAL_IN_THREAD``, initialize a
        fixture git repository, run phase A, release its marker, write the
        receipt expected by the live B CLI, and move the synthetic A instant
        back one minute so post-A test messages are not future-dated.
    After: return the isolated flight directory and its A journal mapping.
    """
    fl_dir = _make_fixtures(tmp_path)
    registry_path = fl_dir / "session_registry.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    entrant = next(row for row in registry["sessions"] if row["code"] == IN_CODE)
    entrant["threadId"] = REAL_IN_THREAD
    _write_json(registry_path, registry)
    _init_fixture_git(fl_dir)

    module = _load_module_under_test()
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    args = _make_phase_a_args(in_thread=REAL_IN_THREAD)
    module.phase_a(fl_dir, args, backups_dir, "SUP-1")
    module._finish_relevo(module._coordination.resolve_coordination_paths(fl_dir))
    journal = module._read_journal(fl_dir)
    _write_json(
        fl_dir / "diseno" / "RECIBO_ACK_CO-11.json",
        {
            "relevo_id": journal["relevo_id"],
            "out_code": OUT_CODE,
            "out_thread": OUT_THREAD,
            "in_code": IN_CODE,
            "in_thread": REAL_IN_THREAD,
            "ack_ts": journal["phase_a_ts"],
            "nonce": "ack-586b",
            "by": "SUP-1",
            "actor_thread": journal["actor_thread"],
            "actor_code": journal["actor_code"],
        },
    )
    journal = _rewrite_586b_phase_a(
        fl_dir,
        journal,
        _shift_586b(journal["phase_a_ts"], -60),
    )
    return fl_dir, journal


def _rewrite_586b_phase_a(fl_dir: Path, journal: dict, phase_a_ts: str) -> dict:
    """Rewrite the A timestamp and matching receipt in one test fixture.

    Before: the fixture is in A_DONE with a receipt tied to its original A
        timestamp.
    During: replace only the timestamp fields needed by a time-window case.
    After: return the updated journal mapping persisted to the fixture.
    """
    rewritten = dict(journal)
    rewritten["phase_a_ts"] = phase_a_ts
    _write_json(fl_dir / "relevo_journal.json", rewritten)
    receipt_path = fl_dir / "diseno" / "RECIBO_ACK_CO-11.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["ack_ts"] = phase_a_ts
    _write_json(receipt_path, receipt)
    return rewritten


def _new_586b_store(path: Path) -> sqlite3.Connection:
    """Create and open a writable synthetic projection for one CLI case.

    Before: ``path`` does not exist in the isolated test directory.
    During: use the existing measured schema helper and open a setup handle.
    After: return a caller-owned connection ready for receiver/message rows.
    """
    _create_user_approval_store(path)
    return sqlite3.connect(path)


def _run_586b_b(
    fl_dir: Path, tmp_path: Path, *extras: str
) -> subprocess.CompletedProcess[str]:
    """Launch live phase B with the real entrant thread and fixture identity.

    Before: ``fl_dir`` has a phase-A journal and receipt.
    During: invoke only the delivered CLI's phase-B branch with optional flags.
    After: return the captured subprocess result without interpreting it.
    """
    return _run_cli(
        "--motor-root",
        str(MOTOR_ROOT),
        "--fl-dir",
        str(fl_dir),
        "--backups-dir",
        str(tmp_path / "backups-cli"),
        "--in-thread",
        REAL_IN_THREAD,
        "--apply-phase",
        "B",
        *extras,
    )


@pytest.mark.parametrize(
    ("environment_value", "expected"),
    [("paso-7", "paso-7"), (None, None), ("   ", None)],
)
def test_232v_v16_paso_id_comes_from_environment(
    environment_value, expected, tmp_path, monkeypatch
) -> None:
    """Record the package step value, including both empty-value boundaries.

    Before: phase A has a hermetic 586c world and the package-step variable is
        either populated, absent, or whitespace-only.
    During: run the real phase-A entry point and decode its actor-identity row.
    After: only ``paso_id`` varies, with the expected string or JSON null.
    """
    module, fl, backups = _world_586c(tmp_path)
    if environment_value is None:
        monkeypatch.delenv("RELEVO_PASO_ID", raising=False)
    else:
        monkeypatch.setenv("RELEVO_PASO_ID", environment_value)

    _run_a_586c(module, fl, backups)

    records = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    actor_record = next(row for row in records if row["change"] == "actor_identity")
    assert actor_record["paso_id"] == expected


def _strip_v16_hours(value):
    """Normalize only clock-bearing fields for the v16 world comparison."""
    if isinstance(value, dict):
        return {
            key: _strip_v16_hours(item)
            for key, item in value.items()
            if key not in {"ts", "started", "phase_a_ts", "ack_deadline"}
        }
    if isinstance(value, list):
        return [_strip_v16_hours(item) for item in value]
    if isinstance(value, str):
        return re.sub(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?[+-]\d{2}:\d{2}",
            "<time>",
            value,
        )
    return value


def test_232v_v16_all_other_actor_fields_and_worlds_match(
    tmp_path, monkeypatch
) -> None:
    """All three environment variants preserve the current actor record and world.

    Before: three independent 586c worlds start from identical fixtures.
    During: run phase A with a value, an absent variable, and whitespace.
    After: only ``paso_id`` varies; actor keys and normalized roster/registry match.
    """
    expected_keys = {
        "ts",
        "by",
        "change",
        "detail",
        "reason",
        "relevo_id",
        "actor_thread",
        "actor_code",
        "paso_id",
    }
    worlds = []
    for index, value in enumerate(("fase-A", None, "   ")):
        world = tmp_path / f"world-{index}"
        world.mkdir()
        module, fl, backups = _world_586c(world)
        if value is None:
            monkeypatch.delenv("RELEVO_PASO_ID", raising=False)
        else:
            monkeypatch.setenv("RELEVO_PASO_ID", value)
        _run_a_586c(module, fl, backups)
        record = next(
            json.loads(line)
            for line in (fl / "roster_changes.jsonl").read_text().splitlines()
            if line and json.loads(line).get("change") == "actor_identity"
        )
        assert set(record) == expected_keys
        assert record["paso_id"] == (
            value.strip() if isinstance(value, str) and value.strip() else None
        )
        worlds.append(
            (
                _strip_v16_hours(json.loads((fl / "flight_roster.json").read_text())),
                _strip_v16_hours(
                    json.loads((fl / "session_registry.json").read_text())
                ),
            )
        )
    assert worlds[0] == worlds[1] == worlds[2], repr(worlds)


def _git_init_586d_rotate(path: Path) -> None:
    """Initialize an isolated Git repository for a rotation fixture.

    Before: ``path`` is an empty temporary directory.
    During: run ``git init`` with that directory as cwd.
    After: Git can resolve the repository common directory from the fixture.
    """
    path.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "init", "-q"], cwd=path, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def _copy_fixture_586d(source: Path, target: Path) -> None:
    """Copy fixture files into the real-flight-shaped temporary directory.

    Before: ``source`` contains the valid 586c fixture files.
    During: copy only files and recreate their relative parent directories.
    After: ``target`` contains an independent byte-for-byte fixture tree.
    """
    for item in source.rglob("*"):
        if item.is_file():
            destination = target / item.relative_to(source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(item.read_bytes())


def _write_link_586d_rotate(dest: Path, motor: Path, *, bom: bool = False) -> Path:
    """Create the destination link used by the real-flight resolver.

    Before: ``dest`` and ``motor`` are isolated toy repositories.
    During: write both motor link keys with an optional UTF-8 BOM.
    After: return the link path for later mutation in broken-link tests.
    """
    path = dest / ".agent" / "config" / "motor_destination_link.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({"motor_checkout": str(motor), "motor_root": str(motor)}).encode(
        "utf-8"
    )
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + data)
    return path


def _world_586d_rotate(tmp_path: Path):
    """Build a valid two-repository real-flight rotation world.

    Before: ``tmp_path`` is an empty pytest temporary root.
    During: initialize motor and destination, copy the valid 586c fixture into
        ``dest/.agent/runtime/flight/v1``, and add the motor link.
    After: return the loaded module, both roots, flight, and backup directory.
    """
    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    _git_init_586d_rotate(motor)
    _git_init_586d_rotate(dest)
    flight = dest / ".agent" / "runtime" / "flight" / "v1"
    flight.mkdir(parents=True)
    seed_root = tmp_path / "seed"
    seed_root.mkdir()
    seed = _make_fixtures(seed_root)
    _copy_fixture_586d(seed, flight)
    _write_link_586d_rotate(dest, motor)
    backups = tmp_path / "backups"
    backups.mkdir()
    return _load_module_under_test(), motor, dest, flight, backups


def _write_suite_586d(motor: Path, worktree: Path | str, level: str) -> Path:
    """Write one synthetic live suite lock in the toy motor.

    Before: ``motor`` is an initialized toy repository.
    During: create the shared lock with the current process and requested level.
    After: return the exact motor lock path used by the rotator.
    """
    path = motor / ".git" / "agent-runtime" / "pytest-canonical.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": "2026-12-01T10:00:00+00:00",
                "cwd": str(worktree),
                "worktree": str(worktree),
                "level": level,
            }
        ),
        encoding="utf-8",
    )
    return path


def _state_586d(fl: Path, backups: Path) -> dict:
    """Capture all phase-A durable bytes for a rejection comparison.

    Before: ``fl`` and ``backups`` contain the current isolated fixture.
    During: read roster, registry, journal, change log, and backup entries.
    After: return a stable byte snapshot suitable for exact equality checks.
    """
    names = (*FILES, "relevo_journal.json")
    return {
        "flight": {
            name: (fl / name).read_bytes() if (fl / name).exists() else None
            for name in names
        },
        "backups": {
            item.name: item.read_bytes() for item in backups.iterdir() if item.is_file()
        },
    }


def _wire_coordination_586d(module, motor: Path, monkeypatch) -> None:
    """Redirect the dynamically loaded coordination module to the toy motor.

    Before: the module's globals may point at the real checkout.
    During: replace project and all three lock paths with toy paths.
    After: every direct coordination probe targets ``motor/.git/agent-runtime``.
    """
    lock_dir = motor / ".git" / "agent-runtime"
    coordination = module._coordination
    monkeypatch.setattr(coordination, "PROJECT_ROOT", motor)
    monkeypatch.setattr(coordination, "CROSS_WORKTREE_LOCK_DIR", lock_dir)
    monkeypatch.setattr(
        coordination, "CROSS_WORKTREE_LOCK_FILE", lock_dir / "pytest-canonical.lock"
    )
    monkeypatch.setattr(coordination, "RELEVO_LOCK_FILE", lock_dir / "relevo.lock")
    monkeypatch.setattr(
        coordination, "RELEVO_SUITE_MUTEX", lock_dir / "relevo_suite.mutex"
    )


@pytest.mark.parametrize(
    ("phase", "where"),
    [
        ("A", "otro"),
        ("A", "enlace"),
        ("B", "otro"),
        ("B", "enlace"),
        ("RB", "otro"),
        ("RB", "enlace"),
    ],
)
def test_586d_the_rotator_sees_the_motor_suite(phase, where, tmp_path) -> None:
    """A live canonical motor suite rejects every rotator phase.

    Before: the motor owns a live ``all`` suite whose worktree is another tree
        or the motor named by the link.
    During: invoke the real rotator admission for A, B, or rollback.
    After: rejection names the live suite and every flight/backup byte is intact.
    """
    module, motor, dest, flight, backups = _world_586d_rotate(tmp_path)
    worktree = tmp_path / "otro" if where == "otro" else motor
    suite = _write_suite_586d(motor, worktree, "all")
    before = _state_586d(flight, backups)
    args = _make_phase_a_args()
    with pytest.raises(module.RotationRejectedError, match="suite canonica viva"):
        if phase == "A":
            module.phase_a(flight, args, backups, "TEST")
        elif phase == "B":
            module.phase_b(flight, args, "TEST")
        else:
            module.rollback(flight, args, "TEST")
    assert _state_586d(flight, backups) == before
    assert suite.exists()
    assert not (motor / ".git" / "agent-runtime" / "relevo.lock").exists()
    assert not (dest / ".git" / "agent-runtime").exists()


def test_586d_a_unit_run_does_not_stop_the_rotator(tmp_path) -> None:
    """A focal unit suite does not block a real phase A.

    Before: a unit-level suite lock is live in the motor.
    During: run phase A through the existing durable fixture path.
    After: the journal is ``A_DONE`` and the phase-A marker is released.
    """
    module, motor, _dest, flight, backups = _world_586d_rotate(tmp_path)
    suite = _write_suite_586d(motor, tmp_path / "otro", "unit")
    module.phase_a(flight, _make_phase_a_args(), backups, "TEST")
    assert module._read_journal(flight)["state"] == "A_DONE"
    assert not (motor / ".git" / "agent-runtime" / "relevo.lock").exists()
    assert suite.exists()


def test_586d_pytest_sees_the_handoff(tmp_path, monkeypatch) -> None:
    """The runner and queue observe a phase-A marker in the motor.

    Before: a valid real flight links a destination to a toy motor.
    During: while phase A writes its journal, probe the runner lock and the
        queue's ``_holders`` view without asserting inside the wrapper.
    After: the phase releases the marker and the queue reports no live holders.
    """
    module, motor, _dest, flight, backups = _world_586d_rotate(tmp_path)
    _wire_coordination_586d(module, motor, monkeypatch)
    from scripts.flight import cola_pytest

    observed = []
    real_write = module._write_journal

    def pointed_write(path, payload):
        result = module._coordination.acquire_cross_worktree_lock(level="unit")
        observed.append(
            (
                result.acquired,
                result.relevo_holder.pid if result.relevo_holder else None,
                "A",
                cola_pytest._holders(motor),
            )
        )
        if result.acquired:
            module._coordination.release_cross_worktree_lock()
        return real_write(path, payload)

    monkeypatch.setattr(module, "_write_journal", pointed_write)
    module.phase_a(flight, _make_phase_a_args(), backups, "TEST")
    assert observed == [(False, os.getpid(), "A", (False, True))]
    assert cola_pytest._holders(motor) == (False, False)


def test_586d_a_broken_link_stops_the_rotator(tmp_path) -> None:
    """A malformed real-flight link rejects phase A before any write.

    Before: the valid fixture has its motor link replaced with malformed bytes.
    During: call the rotator's phase-A admission.
    After: the unresolved motor-lock error is raised and all durable state is
        byte-for-byte unchanged.
    """
    module, motor, dest, flight, backups = _world_586d_rotate(tmp_path)
    (dest / ".agent" / "config" / "motor_destination_link.json").write_bytes(b"{roto")
    before = _state_586d(flight, backups)
    with pytest.raises(
        module.RotationRejectedError, match="cerrojos del motor sin resolver"
    ):
        module.phase_a(flight, _make_phase_a_args(), backups, "TEST")
    assert _state_586d(flight, backups) == before
    assert not (motor / ".git" / "agent-runtime").exists()
    assert not (dest / ".git" / "agent-runtime").exists()


def test_586d_phase_a_releases_its_marker(tmp_path, monkeypatch) -> None:
    """A completed phase A releases its motor marker before phase B starts.

    Before: a valid real flight can complete phase A using the shared motor lock.
    During: start a subsequent phase with a distinct synthetic PID and inspect
        the marker written by that admission.
    After: A left no marker, B enters, and the synthetic marker is cleaned up.
    """
    module, motor, dest, flight, backups = _world_586d_rotate(tmp_path)
    module.phase_a(flight, _make_phase_a_args(), backups, "TEST")
    motor_marker = motor / ".git" / "agent-runtime" / "relevo.lock"
    dest_marker = dest / ".git" / "agent-runtime" / "relevo.lock"
    assert not motor_marker.exists()
    assert not dest_marker.exists()
    monkeypatch.setattr(module.os, "getpid", lambda: 999999)
    paths, _ = module._start_relevo(flight, "B", "TEST", _make_phase_a_args())
    assert paths.relevo_lock == motor_marker
    assert json.loads(paths.relevo_lock.read_text(encoding="utf-8"))["pid"] == 999999
    paths.relevo_lock.unlink()


@pytest.mark.parametrize("case", ["borrado", "mutex"])
def test_586d_a_marker_left_behind_does_not_undo_phase_a(
    case, tmp_path, monkeypatch, capsys
) -> None:
    """A cleanup failure leaves successful phase-A state intact.

    Before: phase A has a valid real-flight fixture and will encounter either a
        denied marker unlink or a busy final mutex.
    During: run phase A with only its final cleanup seam changed.
    After: the journal is ``A_DONE``, the roster contains the entrant, stderr
        reports the marker cleanup issue, and the marker remains.
    """
    module, motor, _dest, flight, backups = _world_586d_rotate(tmp_path)
    marker = motor / ".git" / "agent-runtime" / "relevo.lock"
    if case == "borrado":
        real_unlink = Path.unlink

        def denied_unlink(path, *args, **kwargs):
            if Path(path).resolve() == marker.resolve():
                raise PermissionError("fixture unlink denied")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", denied_unlink)
    else:
        real_acquire = module._coordination.acquire_relevo_suite_mutex
        calls = []

        def busy_on_second(path):
            calls.append(path)
            if len(calls) == 2:
                return False
            return real_acquire(path)

        monkeypatch.setattr(
            module._coordination, "acquire_relevo_suite_mutex", busy_on_second
        )
    module.phase_a(flight, _make_phase_a_args(), backups, "TEST")
    assert module._read_journal(flight)["state"] == "A_DONE"
    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    assert roster["active_roles"]["orquestador"]["session_code"] == IN_CODE
    error = capsys.readouterr().err
    assert "no se pudo liberar el marcador de relevo" in error
    assert "FASE A FALLIDA" not in error
    assert marker.exists()
    if case == "borrado":
        real_unlink(marker)
    else:
        marker.unlink()
