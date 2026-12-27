"""Focused phase-B and rollback contract tests for the real coordinator."""

from __future__ import annotations

import copy
import datetime
import importlib.util
import json
from pathlib import Path

import pytest


HELPERS_PATH = Path(__file__).with_name("test_rotate_coordinator_real.py")
HELPERS_SPEC = importlib.util.spec_from_file_location(
    "rotate_helpers_387b", HELPERS_PATH
)
assert HELPERS_SPEC is not None and HELPERS_SPEC.loader is not None
HELPERS = importlib.util.module_from_spec(HELPERS_SPEC)
HELPERS_SPEC.loader.exec_module(HELPERS)

OUT_CODE = HELPERS.OUT_CODE
IN_CODE = HELPERS.IN_CODE
OUT_THREAD = HELPERS.OUT_THREAD
IN_THREAD = HELPERS.IN_THREAD
SECOND_CODE = "CO-12"
SECOND_THREAD = "mcp:incoming-second"
_load_module = HELPERS._load_module
_load_writer = HELPERS._load_writer
_make_fixtures = HELPERS._make_fixtures
_make_phase_a_args = HELPERS._make_phase_a_args
_write_json = HELPERS._write_json


def _read(path: Path) -> dict:
    """Read one canonical fixture JSON document."""
    return json.loads(path.read_text(encoding="utf-8"))


def _write_receipt(
    module, fl: Path, args, *, ack_ts: str | None = None, nonce: str = "n-1"
) -> Path:
    """Create only a test producer receipt inside the isolated flight."""
    journal = module._read_journal(fl)
    path = fl / "diseno" / f"RECIBO_ACK_{args.in_code}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(
        path,
        {
            "relevo_id": journal["relevo_id"],
            "out_code": args.out_code,
            "out_thread": args.out_thread,
            "in_code": args.in_code,
            "in_thread": args.in_thread,
            "ack_ts": ack_ts or journal["phase_a_ts"],
            "nonce": nonce,
            "by": "SUP-1",
            "actor_thread": args.actor_thread,
            "actor_code": "TEST",
        },
    )
    return path


def _a_fixture(tmp_path: Path, *, extra: bool = False, expired: bool = False):
    """Build a real A_DONE fixture and its isolated ACK receipt."""
    module = _load_module()
    module.W = _load_writer()
    fl = _make_fixtures(tmp_path)
    if extra:
        roster = _read(fl / "flight_roster.json")
        roster["active_roles"]["orquestador"]["nota_sintetica"] = "control-x1"
        _write_json(fl / "flight_roster.json", roster)
    args = _make_phase_a_args()
    backups = tmp_path / "backups"
    backups.mkdir()
    module.phase_a(fl, args, backups, "TEST")
    journal = module._read_journal(fl)
    if expired:
        journal["phase_a_ts"] = "2020-01-01T00:00:00+00:00"
        journal["ack_deadline"] = "2020-01-01T00:15:00+00:00"
        _write_json(module._journal_path(fl), journal)
    args.ack_receipt = str(fl / "diseno" / f"RECIBO_ACK_{args.in_code}.json")
    _write_receipt(module, fl, args)
    return module, fl, args


def _add_second_incoming(fl: Path) -> None:
    """Add a real pending registry row for the next coordinator."""
    registry_path = fl / "session_registry.json"
    registry = _read(registry_path)
    registry["sessions"].append(
        {
            "code": SECOND_CODE,
            "role": "orquestadora",
            "slot": "coordinadora-12",
            "threadId": SECOND_THREAD,
            "started": "2026-10-28T10:00:00+00:00",
            "status": "PENDIENTE_ACK",
        }
    )
    _write_json(registry_path, registry)


def _run_second_relevo(
    module, fl: Path, first_args, backups: Path, *, out_code: str, out_thread: str
):
    """Run A2 and B2 from the first relay's closed journal."""
    _add_second_incoming(fl)
    second_args = _make_phase_a_args(
        out_code=out_code,
        out_thread=out_thread,
        in_code=SECOND_CODE,
        in_thread=SECOND_THREAD,
        slot="coordinadora-12",
        package="fixture-second",
        approved_by="fixture-second",
    )
    second_backups = backups / "second"
    second_backups.mkdir()
    module.phase_a(fl, second_args, second_backups, "TEST")
    journal_a2 = module._read_journal(fl)
    second_args.ack_receipt = str(fl / "diseno" / f"RECIBO_ACK_{SECOND_CODE}.json")
    return second_args, journal_a2


def test_phase_b_validates_receipt_identity_window_and_nonce_without_writes(
    tmp_path: Path,
):
    """Five invalid receipts reject before any flight artifact is changed."""
    module, fl, args = _a_fixture(tmp_path)
    receipt = fl / "diseno" / f"RECIBO_ACK_{IN_CODE}.json"
    cases = [
        ("missing", None),
        ("empty", {"nonce": ""}),
        ("identity", {"in_thread": "wrong"}),
        ("late", {"ack_ts": "2020-01-01T00:00:00+00:00"}),
        ("nonce", {"nonce": "reused"}),
    ]
    journal = module._read_journal(fl)
    journal["consumed_nonces"] = {"reused": "other-relevo"}
    _write_json(module._journal_path(fl), journal)
    original = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    for kind, update in cases:
        if kind == "missing":
            receipt.unlink()
        else:
            current = _read(receipt) if receipt.exists() else {}
            current.update(update or {})
            _write_json(receipt, current)
        before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
        try:
            module.phase_b(fl, args, "TEST")
        except module.RotationRejectedError:
            pass
        else:
            pytest.fail(f"caso invalido aceptado: {kind}")
        assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before
        if kind == "missing":
            _write_receipt(module, fl, args, nonce="valid-after-missing")
        else:
            _write_receipt(module, fl, args, nonce="valid-after-" + kind)
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == original


def _146z_rollback_fixture(tmp_path: Path, rows: list[dict]):
    """Build an expired A fixture with extra supervisor-post rows.

    Before: ``rows`` are complete synthetic registry rows for one isolated
        flight fixture.
    During: append them before phase A and make the resulting journal expired.
    After: return the loaded module, flight directory, args, and backup path.
    """
    module = _load_module()
    module.W = _load_writer()
    fl = _make_fixtures(tmp_path)
    registry = _read(fl / "session_registry.json")
    registry["sessions"].extend(rows)
    _write_json(fl / "session_registry.json", registry)
    args = _make_phase_a_args()
    backups = tmp_path / "backups"
    backups.mkdir()
    module.phase_a(fl, args, backups, "TEST")
    journal = module._read_journal(fl)
    journal["phase_a_ts"] = "2020-01-01T00:00:00+00:00"
    journal["ack_deadline"] = "2020-01-01T00:15:00+00:00"
    _write_json(module._journal_path(fl), journal)
    return module, fl, args, backups


def test_phase_b_is_idempotent_repairs_partial_and_preserves_x1(
    tmp_path: Path, monkeypatch
):
    """B reuses its first timestamp and repairs a durable partial transition."""
    module, fl, args = _a_fixture(tmp_path, extra=True)
    original_save = module.save_registry
    failed = {"value": False}

    def fail_before_save(path, data):
        if not failed["value"]:
            failed["value"] = True
            raise OSError("save B failure")
        return original_save(path, data)

    monkeypatch.setattr(module, "save_registry", fail_before_save)
    with pytest.raises(OSError):
        module.phase_b(fl, args, "TEST")
    partial_journal = module._read_journal(fl)
    assert partial_journal["state"] == "B_INTENT"
    repaired_active_ts = partial_journal["active_ts"]
    assert repaired_active_ts
    assert "activo_ts" not in next(
        row
        for row in _read(fl / "session_registry.json")["sessions"]
        if row["code"] == IN_CODE
    )
    monkeypatch.setattr(module, "save_registry", original_save)
    module.phase_b(fl, args, "TEST")
    first_journal = module._read_journal(fl)
    first_registry = _read(fl / "session_registry.json")
    first_log = (fl / "roster_changes.jsonl").read_bytes()
    assert first_journal["active_ts"] == repaired_active_ts
    assert (
        next(
            row["activo_ts"]
            for row in first_registry["sessions"]
            if row["code"] == IN_CODE
        )
        == repaired_active_ts
    )
    assert (
        _read(fl / "flight_roster.json")["active_roles"]["orquestador"][
            "nota_sintetica"
        ]
        == "control-x1"
    )
    module.phase_b(fl, args, "TEST")
    assert module._read_journal(fl) == first_journal
    assert _read(fl / "session_registry.json") == first_registry
    assert (fl / "roster_changes.jsonl").read_bytes() == first_log


def test_phase_b_repairs_sealed_intent_after_deadline(tmp_path: Path, monkeypatch):
    """A sealed B_INTENT remains repairable after its initial window expires."""
    module, fl, args = _a_fixture(tmp_path)
    original_save = module.save_registry

    def fail_before_save(path, data):
        raise OSError("save B failure")

    monkeypatch.setattr(module, "save_registry", fail_before_save)
    with pytest.raises(OSError):
        module.phase_b(fl, args, "TEST")
    partial = module._read_journal(fl)
    sealed_active_ts = partial["active_ts"]
    partial.update(
        {
            "phase_a_ts": "2020-01-01T00:00:00+00:00",
            "ack_deadline": "2020-01-01T00:15:00+00:00",
        }
    )
    _write_json(module._journal_path(fl), partial)
    monkeypatch.setattr(module, "save_registry", original_save)
    _write_receipt(
        module,
        fl,
        args,
        ack_ts="2020-01-01T00:01:00+00:00",
        nonce=partial["ack_nonce"],
    )
    module.phase_b(fl, args, "TEST")
    journal = module._read_journal(fl)
    registry = _read(fl / "session_registry.json")
    assert journal["state"] == "B_DONE"
    assert journal["active_ts"] == sealed_active_ts
    assert (
        next(row["activo_ts"] for row in registry["sessions"] if row["code"] == IN_CODE)
        == sealed_active_ts
    )


def test_phase_b_rejects_live_foreign_marker_for_any_phase(tmp_path: Path, monkeypatch):
    """B never overwrites a live marker owned by another process."""
    module, fl, args = _a_fixture(tmp_path)
    paths = module._coordination.resolve_coordination_paths(fl)
    paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.relevo_lock.write_text(
        json.dumps({"pid": 9999, "phase": "A"}), encoding="utf-8"
    )
    monkeypatch.setattr(module._coordination, "is_pid_running", lambda pid: True)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="relevo ya en curso"):
        module.phase_b(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before
    assert paths.relevo_lock.exists()


def test_phase_b_missing_threads_fails_closed_without_writes(tmp_path: Path):
    """Arguments without thread identities cannot reach the B write path."""
    module, fl, valid_args = _a_fixture(tmp_path)
    incomplete = type(
        "IncompleteArgs",
        (),
        {
            "in_code": valid_args.in_code,
            "out_code": valid_args.out_code,
            "reason": valid_args.reason,
            "ack_receipt": valid_args.ack_receipt,
        },
    )()
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match=r"identidad.*incompleta"):
        module.phase_b(fl, incomplete, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


def test_phase_b_rejects_roster_identity_mismatch_without_writes(tmp_path: Path):
    """B rejects a roster entrant whose thread differs from the requested one."""
    module, fl, args = _a_fixture(tmp_path)
    roster = _read(fl / "flight_roster.json")
    module.orchestrator_entry(roster["active_roles"])["threadId"] = "mcp:foreign"
    _write_json(fl / "flight_roster.json", roster)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="identidad entrante"):
        module.phase_b(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


@pytest.mark.parametrize(
    ("estado", "thread_id", "message"),
    [
        ("ACTIVO", "mcp:foreign", "identidad entrante"),
        ("ACTIVO", IN_THREAD, "estado no es PENDIENTE_ACK"),
        ("SALIENTE_MUERTO", IN_THREAD, "estado no es PENDIENTE_ACK"),
    ],
)
def test_phase_b_rejects_foreign_or_invalid_roster_state_without_writes(
    tmp_path: Path, estado: str, thread_id: str, message: str
):
    """B requires the A_DONE roster identity and PENDIENTE_ACK state."""
    module, fl, args = _a_fixture(tmp_path)
    roster = _read(fl / "flight_roster.json")
    entry = module.orchestrator_entry(roster["active_roles"])
    entry["threadId"] = thread_id
    entry["estado"] = estado
    _write_json(fl / "flight_roster.json", roster)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match=message):
        module.phase_b(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


def test_phase_b_rejects_expired_phase_a_window_without_writes(tmp_path: Path):
    """B rejects an expired phase-A journal before validating or writing ACK effects."""
    module, fl, args = _a_fixture(tmp_path, expired=True)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(
        module.RotationRejectedError, match=r"plazo de fase B vencido \(900 s\)"
    ):
        module.phase_b(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


@pytest.mark.parametrize("sequence", ["b", "b_then_rejected_rollback", "rollback"])
def test_multi_relevo_gets_new_id_and_preserves_nonce_history(
    tmp_path: Path, sequence: str
):
    """Closed journals never make a later relay look like the prior relay."""
    module, fl, first_args = _a_fixture(tmp_path, expired=sequence == "rollback")
    first_backups = tmp_path / "backups"
    first_nonce = "nonce-first-relevo"
    _write_receipt(module, fl, first_args, nonce=first_nonce)
    if sequence == "rollback":
        module.rollback(fl, first_args, "TEST")
    else:
        module.phase_b(fl, first_args, "TEST")
        if sequence == "b_then_rejected_rollback":
            with pytest.raises(module.RotationRejectedError, match="fase B"):
                module.rollback(fl, first_args, "TEST")
    journal_1 = module._read_journal(fl)
    second_args, journal_2 = _run_second_relevo(
        module,
        fl,
        first_args,
        first_backups,
        out_code=first_args.in_code if sequence != "rollback" else OUT_CODE,
        out_thread=first_args.in_thread if sequence != "rollback" else OUT_THREAD,
    )
    assert journal_2["relevo_id"] != journal_1["relevo_id"]
    assert journal_2["consumed_nonces"] == {}

    if sequence != "rollback":
        _write_receipt(module, fl, second_args, nonce=first_nonce)
        before_reused_nonce = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
        with pytest.raises(module.RotationRejectedError, match="nonce ACK reutilizado"):
            module.phase_b(fl, second_args, "TEST")
        assert {
            name: (fl / name).read_bytes() for name in HELPERS.FILES
        } == before_reused_nonce

    second_nonce = "nonce-second-relevo"
    _write_receipt(module, fl, second_args, nonce=second_nonce)
    module.phase_b(fl, second_args, "TEST")
    journal_2_done = module._read_journal(fl)
    assert journal_2_done["state"] == "B_DONE"
    assert journal_2_done["relevo_id"] != journal_1["relevo_id"]
    before_foreign_b = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="B_DONE de otro relevo"):
        module.phase_b(fl, first_args, "TEST")
    assert {
        name: (fl / name).read_bytes() for name in HELPERS.FILES
    } == before_foreign_b
    activation_lines = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and '"change": "orquestador_activation_ack"' in line
    ]
    assert sum(
        f"relevo_id={journal_1['relevo_id']}" in row["detail"]
        for row in activation_lines
    ) == (1 if sequence == "b" or sequence == "b_then_rejected_rollback" else 0)
    assert (
        sum(
            f"relevo_id={journal_2_done['relevo_id']}" in row["detail"]
            for row in activation_lines
        )
        == 1
    )


def test_rollback_restores_surfaces_append_only_and_preserves_limit(tmp_path: Path):
    """Expired rollback restores the snapshot with a new version and no limit write."""
    module, fl, args = _a_fixture(tmp_path, extra=True, expired=True)
    sentinel = tmp_path / "limite.json"
    sentinel.write_bytes(b"LIMITE\x00intacto\xff")
    before_log = (fl / "roster_changes.jsonl").read_bytes()
    module.rollback(fl, args, "TEST")
    roster = _read(fl / "flight_roster.json")
    registry = _read(fl / "session_registry.json")
    assert roster["active_roles"]["orquestador"]["session_code"] == OUT_CODE
    assert roster["active_roles"]["orquestador"]["version"] == 4
    assert roster["active_roles"]["orquestador"]["nota_sintetica"] == "control-x1"
    assert registry["orquestador_activo"] == OUT_CODE
    assert sentinel.read_bytes() == b"LIMITE\x00intacto\xff"
    assert (fl / "roster_changes.jsonl").read_bytes().startswith(before_log)
    journal = module._read_journal(fl)
    assert journal["state"] == "RB_DONE"
    first = copy.deepcopy(journal)
    module.rollback(fl, args, "TEST")
    assert module._read_journal(fl) == first


def test_rollback_preserves_sessions_added_after_phase_a(tmp_path: Path):
    """Rollback restores only A-touched sessions and preserves unrelated rows."""
    module, fl, args = _a_fixture(tmp_path, expired=True)
    journal = module._read_journal(fl)
    registry = _read(fl / "session_registry.json")
    registry["sessions"].extend(
        [
            {
                "code": "IM-999",
                "role": "implantador",
                "slot": "builder-999",
                "threadId": "mcp:implantador-999",
                "started": "2026-12-13T10:00:00+00:00",
                "status": "ACTIVA",
            },
            {
                "code": "IM-998",
                "role": "implantador",
                "slot": "builder-998",
                "threadId": "mcp:implantador-998",
                "started": "2026-12-13T10:00:00+00:00",
                "status": "ACTIVA",
            },
        ]
    )
    registry["sessions"][-1]["status"] = "ACTIVA-MODIFICADA"
    _write_json(fl / "session_registry.json", registry)
    expected_unrelated = {
        row["code"]: copy.deepcopy(row)
        for row in registry["sessions"]
        if row["code"] in {"IM-998", "IM-999"}
    }
    module.rollback(fl, args, "TEST")
    after = _read(fl / "session_registry.json")
    actual_unrelated = {
        row["code"]: row
        for row in after["sessions"]
        if row["code"] in expected_unrelated
    }
    assert actual_unrelated == expected_unrelated
    snapshot_by_code = {
        row["code"]: row for row in journal["snapshot"]["registry_sessions"]
    }
    touched = {OUT_CODE, IN_CODE, "SUP-1"}
    actual_touched = {
        row["code"]: row for row in after["sessions"] if row["code"] in touched
    }
    assert actual_touched == {code: snapshot_by_code[code] for code in touched}


def test_phase_b_rejects_valid_ack_after_completed_rollback_without_writes(
    tmp_path: Path,
):
    """A valid late receipt cannot reopen a completed rollback window."""
    module, fl, args = _a_fixture(tmp_path, expired=True)
    module.rollback(fl, args, "TEST")
    assert module._read_journal(fl)["state"] == "RB_DONE"
    _write_receipt(module, fl, args, nonce="valid-after-rollback")
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="rollback"):
        module.phase_b(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


@pytest.mark.parametrize("seconds", [899, 901])
def test_phase_b_deadline_boundary(tmp_path: Path, monkeypatch, seconds: int):
    """B accepts 899 seconds and rejects 901 seconds from phase A."""
    module, fl, args = _a_fixture(tmp_path)
    current = "2026-12-13T12:00:00+00:00"
    phase = (
        module._parse_ts(current) - datetime.timedelta(seconds=seconds)
    ).isoformat()
    journal = module._read_journal(fl)
    journal.update(
        {
            "phase_a_ts": phase,
            "ack_deadline": (
                module._parse_ts(phase) + datetime.timedelta(seconds=900)
            ).isoformat(),
        }
    )
    _write_json(module._journal_path(fl), journal)
    _write_receipt(module, fl, args, ack_ts=phase, nonce=f"boundary-{seconds}")
    monkeypatch.setattr(module, "now", lambda: current)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    if seconds == 899:
        module.phase_b(fl, args, "TEST")
        assert module._read_journal(fl)["state"] == "B_DONE"
    else:
        with pytest.raises(
            module.RotationRejectedError, match=r"plazo de fase B vencido \(900 s\)"
        ):
            module.phase_b(fl, args, "TEST")
        assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


def test_phase_b_rejects_future_ack_without_writes(tmp_path: Path):
    """B rejects an ACK timestamp later than the current clock."""
    module, fl, args = _a_fixture(tmp_path)
    journal = module._read_journal(fl)
    future_ack = (
        module._parse_ts(journal["phase_a_ts"]) + datetime.timedelta(seconds=5)
    ).isoformat()
    _write_receipt(module, fl, args, ack_ts=future_ack)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="ACK fuera"):
        module.phase_b(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


def test_rollback_rejects_open_ack_window_without_writes(tmp_path: Path):
    """Rollback is unavailable while the ACK deadline remains open."""
    module, fl, args = _a_fixture(tmp_path)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="ACK aun dentro"):
        module.rollback(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


def test_rollback_rejects_roster_cas_mismatch_without_writes(tmp_path: Path):
    """Rollback rejects a roster version changed after phase A."""
    module, fl, args = _a_fixture(tmp_path, expired=True)
    roster = _read(fl / "flight_roster.json")
    module.orchestrator_entry(roster["active_roles"])["version"] += 1
    _write_json(fl / "flight_roster.json", roster)
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="CAS de rollback"):
        module.rollback(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


def test_rollback_rejects_corrupt_backup_without_writes(tmp_path: Path):
    """Rollback rejects a changed phase-A backup before writing flight files."""
    module, fl, args = _a_fixture(tmp_path, expired=True)
    journal = module._read_journal(fl)
    backup = Path(journal["backup_paths"]["flight_roster.json"])
    backup.write_bytes(backup.read_bytes() + b"corrupt")
    before = {name: (fl / name).read_bytes() for name in HELPERS.FILES}
    with pytest.raises(module.RotationRejectedError, match="hash de rollback"):
        module.rollback(fl, args, "TEST")
    assert {name: (fl / name).read_bytes() for name in HELPERS.FILES} == before


def test_rollback_is_reentrant_after_registry_failure(tmp_path: Path, monkeypatch):
    """RB_INTENT remains durable and retry completes without a second log line."""
    module, fl, args = _a_fixture(tmp_path, expired=True)
    original_save = module.save_registry
    calls = {"count": 0}

    def fail_once(path, data):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("rollback registry failure")
        return original_save(path, data)

    monkeypatch.setattr(module, "save_registry", fail_once)
    with pytest.raises(OSError):
        module.rollback(fl, args, "TEST")
    assert module._read_journal(fl)["state"] == "RB_INTENT"
    monkeypatch.setattr(module, "save_registry", original_save)
    module.rollback(fl, args, "TEST")
    assert module._read_journal(fl)["state"] == "RB_DONE"
    lines = (fl / "roster_changes.jsonl").read_text(encoding="utf-8").splitlines()
    assert sum('"change": "relevo_rollback"' in line for line in lines) == 1


def test_146z_m06_public_rollback_full_rows(tmp_path: Path) -> None:
    """M-06: public rollback preserves complete later rows.

    Before: three marked rows are in an expired A journal.
    During: change state and note, then invoke ``rollback``.
    After: all three rows retain later fields and have the old parent marker;
        the rollback detail is an exact full string.
    """
    rows = [
        HELPERS._146z_row(
            "TR-146Z-C06-A", "triaje", "00000000-0000-0000-0000-000000000101"
        ),
        HELPERS._146z_row(
            "IM-146Z-C06-B",
            "implantacion",
            "00000000-0000-0000-0000-000000000102",
            status="PAUSADA",
        ),
        HELPERS._146z_row(
            "TR-146Z-C06-C", "triaje", "00000000-0000-0000-0000-000000000103"
        ),
    ]
    module, fl, args, _backups = _146z_rollback_fixture(tmp_path, rows)
    registry = _read(fl / "session_registry.json")
    first = next(row for row in registry["sessions"] if row["code"] == rows[0]["code"])
    first["status"] = "ENTREGADA"
    first["nota"] += " | nota posterior"
    next(row for row in registry["sessions"] if row["code"] == rows[1]["code"])[
        "status"
    ] = "ACTIVA"
    _write_json(fl / "session_registry.json", registry)
    expected = [copy.deepcopy(row) for row in rows]
    expected[0]["status"] = "ENTREGADA"
    expected[0]["reporta_a"] = "SUP-1"
    expected[0]["nota"] = (
        "nota TR-146Z-C06-A | puesto_supervisora:SUP-1 | fin | nota posterior"
    )
    expected[1]["status"] = "ACTIVA"
    expected[1]["reporta_a"] = "SUP-1"
    expected[1]["nota"] = "nota IM-146Z-C06-B | puesto_supervisora:SUP-1 | fin"
    expected[2]["reporta_a"] = "SUP-1"
    module.rollback(fl, args, "TEST")
    journal = module._read_journal(fl)
    after = _read(fl / "session_registry.json")
    actual = {row["code"]: row for row in after["sessions"]}
    assert actual[rows[0]["code"]] == expected[0]
    assert actual[rows[1]["code"]] == expected[1]
    assert actual[rows[2]["code"]] == expected[2]
    events = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    event = [item for item in events if item["change"] == "relevo_rollback"][-1]
    assert event["detail"] == (
        f"relevo_id={journal['relevo_id']}; rollback CO-11 -> CO-10; "
        f"version {journal['rollback_version']}; "
        "puesto_devuelto=TR-146Z-C06-A,IM-146Z-C06-B,TR-146Z-C06-C"
    )


def test_146z_m07_public_rollback_full_no_return(tmp_path: Path) -> None:
    """M-07: public rollback leaves altered rows byte-for-byte intact.

    Before: three moved rows are altered, one deleted, and two ineligible rows
        remain in the registry.
    During: invoke ``rollback`` and capture every current complete row first.
    After: surviving rows equal those captures and detail names only the three
        eligible non-returned codes.
    """
    rows = [
        HELPERS._146z_row(
            "TR-146Z-C07-A", "triaje", "00000000-0000-0000-0000-000000000111"
        ),
        HELPERS._146z_row(
            "IM-146Z-C07-B", "implantacion", "00000000-0000-0000-0000-000000000112"
        ),
        HELPERS._146z_row(
            "TR-146Z-C07-C", "triaje", "00000000-0000-0000-0000-000000000113"
        ),
        {
            "code": "SUP-0",
            "role": "supervisora",
            "threadId": "mcp:sup-0",
            "status": "ACTIVA",
        },
        HELPERS._146z_row(
            "IM-146Z-C07-SUP0",
            "implantacion",
            "00000000-0000-0000-0000-000000000114",
            reporta_a="SUP-0",
            nota="puesto_supervisora:SUP-0",
        ),
        HELPERS._146z_row(
            "IM-146Z-C07-DONE",
            "implantacion",
            "00000000-0000-0000-0000-000000000115",
            status="ENTREGADA",
        ),
    ]
    module, fl, args, _backups = _146z_rollback_fixture(tmp_path, rows)
    registry = _read(fl / "session_registry.json")
    by_code = {row["code"]: row for row in registry["sessions"]}
    by_code[rows[0]["code"]].update(
        {"reporta_a": "CO-99", "nota": "puesto_supervisora:CO-99"}
    )
    by_code[rows[2]["code"]]["nota"] = "sin marca"
    registry["sessions"] = [
        row for row in registry["sessions"] if row["code"] != rows[1]["code"]
    ]
    expected = {
        code: copy.deepcopy(by_code[code])
        for code in (
            rows[0]["code"],
            rows[2]["code"],
            "IM-146Z-C07-SUP0",
            "IM-146Z-C07-DONE",
        )
    }
    _write_json(fl / "session_registry.json", registry)
    module.rollback(fl, args, "TEST")
    journal = module._read_journal(fl)
    actual = {
        row["code"]: row for row in _read(fl / "session_registry.json")["sessions"]
    }
    assert {code: actual[code] for code in expected} == expected
    assert rows[1]["code"] not in actual
    events = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    event = [item for item in events if item["change"] == "relevo_rollback"][-1]
    assert event["detail"] == (
        f"relevo_id={journal['relevo_id']}; rollback CO-11 -> CO-10; "
        f"version {journal['rollback_version']}; "
        "puesto_no_devuelto=TR-146Z-C07-A,IM-146Z-C07-B,TR-146Z-C07-C"
    )


def test_146z_m08_public_rollback_same_error_and_rows(
    tmp_path: Path, monkeypatch
) -> None:
    """M-08: public rollback replays after the identical error.

    Before: an expired journal contains two marked post rows.
    During: save once, raise one saved error object, then invoke ``rollback``
        again with the real writer.
    After: the same error object is observed and the second pass reaches RB_DONE
        with complete rows and exact detail.
    """
    rows = [
        HELPERS._146z_row(
            "TR-146Z-C08-A", "triaje", "00000000-0000-0000-0000-000000000121"
        ),
        HELPERS._146z_row(
            "IM-146Z-C08-B", "implantacion", "00000000-0000-0000-0000-000000000122"
        ),
    ]
    module, fl, args, _backups = _146z_rollback_fixture(tmp_path, rows)
    real_save = module.save_registry
    error = RuntimeError("same rollback error")
    failed = {"value": False}

    def save_then_fail(path, data):
        real_save(path, data)
        if not failed["value"]:
            failed["value"] = True
            raise error

    monkeypatch.setattr(module, "save_registry", save_then_fail)
    with pytest.raises(RuntimeError) as info:
        module.rollback(fl, args, "TEST")
    assert info.value is error
    assert module._read_journal(fl)["state"] == "RB_INTENT"
    after_cut = {
        row["code"]: row for row in _read(fl / "session_registry.json")["sessions"]
    }
    assert after_cut[rows[0]["code"]] == rows[0]
    assert after_cut[rows[1]["code"]] == rows[1]
    cut_events = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert not [item for item in cut_events if item["change"] == "relevo_rollback"]
    monkeypatch.setattr(module, "save_registry", real_save)
    module.rollback(fl, args, "TEST")
    journal = module._read_journal(fl)
    assert journal["state"] == "RB_DONE"
    final = {
        row["code"]: row for row in _read(fl / "session_registry.json")["sessions"]
    }
    assert final[rows[0]["code"]] == rows[0]
    assert final[rows[1]["code"]] == rows[1]
    events = [
        json.loads(line)
        for line in (fl / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    rollback_events = [item for item in events if item["change"] == "relevo_rollback"]
    assert len(rollback_events) == 1
    event = rollback_events[0]
    assert event["detail"] == (
        f"relevo_id={journal['relevo_id']}; rollback CO-11 -> CO-10; "
        f"version {journal['rollback_version']}; puesto_devuelto=TR-146Z-C08-A,IM-146Z-C08-B"
    )
