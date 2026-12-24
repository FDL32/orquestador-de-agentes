"""Tests for the real coordinator rotation copy.

The fixtures are intentionally small, local, and created in each test so the
rehearsal never reads the live flight directory.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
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
    """An _atomic_write_json failure inside write_ancestro_directo leaves the roster untouched.

    Before: phase_a has already written the orchestrator rotation; a wrapper around
        write_ancestro_directo snapshots the roster bytes right before delegating to the
        real writer, then installs a scoped _atomic_write_json failure ONLY around that
        delegated call (never around phase_a's earlier writes) unless WOT_194B_MUTANT is
        exactly "m03_sin_inyeccion" (the negative control that skips the injection).
    During: phase_a runs once.
    After: with the injection active, the failure propagates out of phase_a, the wrapper
        ran exactly once, and the roster is byte-identical to the pre-write snapshot, with
        no ancestro_directo field. Without the injection (the negative control), phase_a
        does not raise, so pytest.raises itself fails the test -- the intended discriminator.
    """
    module = _load_module_under_test()
    fl_dir = _make_fixtures(tmp_path)
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()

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
    assert after == snapshot["bytes"]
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
