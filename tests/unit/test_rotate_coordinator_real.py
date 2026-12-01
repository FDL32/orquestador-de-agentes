"""Tests for the real coordinator rotation copy.

The fixtures are intentionally small, local, and created in each test so the
rehearsal never reads the live flight directory.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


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


def _init_fixture_git(path: Path) -> None:
    """Give a coordination fixture its own git-common-dir."""
    result = subprocess.run(
        ["git", "init"], cwd=path, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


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
    return fl_dir


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the delivered module as a real subprocess.

    Before: args contains a complete CLI invocation after the module path.
    During: executes the module with the current test interpreter.
    After: returns captured stdout, stderr, and the literal process return code.
    """
    return subprocess.run(
        [sys.executable, str(MODULE_PATH), *args],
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
        "slot": "coordinadora-11",
        "package": "fixture",
        "approved_by": "fixture",
        "reason": "test",
    }
    base.update(overrides)
    return type("Args", (), base)()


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
    args = type(
        "Args",
        (),
        {"in_code": "CO-11", "out_code": "CO-10", "reason": "test"},
    )()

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
