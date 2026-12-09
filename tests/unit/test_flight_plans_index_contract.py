"""Contract tests for the flight-plans registry reconciliation rules."""

from pathlib import Path

import pytest


REGISTRY_STATES = {"VIVO", "FLOWN", "SUPERSEDED", "MUERTO", "NO_EJECUTABLE"}


def reconcile_index_row(
    index_path: Path, backlog_path: Path, flight_plans_path: Path
) -> str:
    """Reconcile a synthetic INDEX row against synthetic backlog and plan files.

    Before: ``index_path`` contains one pipe-delimited row with a ticket ID.
    During: the referenced ticket and plan are checked without touching production data.
    After: return ``VIVO`` only when both the pending backlog entry and plan exist;
    otherwise return ``STALE``.
    """
    row = index_path.read_text(encoding="utf-8")
    ticket_id = next(
        part.strip() for part in row.split("|") if part.strip().startswith("WOT-")
    )
    backlog = backlog_path.read_text(encoding="utf-8")
    ticket_is_pending = (
        ticket_id in backlog and f"{ticket_id} [archived]" not in backlog
    )
    plan_exists = any(
        path.exists()
        for folder in ("queued", "in_flight")
        for path in flight_plans_path.joinpath(folder).glob(f"*{ticket_id}*")
    )
    return "VIVO" if ticket_is_pending and plan_exists else "STALE"


def write_synthetic_fixture(
    tmp_path: Path, *, archived: bool = False, with_plan: bool = True
) -> tuple[Path, Path, Path]:
    """Create isolated registry, backlog, and plan fixtures.

    Before: ``tmp_path`` is an empty pytest-managed directory.
    During: write only synthetic files and directories under ``tmp_path``.
    After: return paths consumed by the reconciliation helper.
    """
    ticket_id = "WOT-2026-043x"
    index_path = tmp_path / "INDEX.md"
    backlog_path = tmp_path / "backlog.md"
    flight_plans_path = tmp_path / "flight_plans"
    (flight_plans_path / "queued").mkdir(parents=True)
    (flight_plans_path / "in_flight").mkdir()
    index_path.write_text(
        f"| FP-20261026-registry | VIVO | {ticket_id} |\n", encoding="utf-8"
    )
    backlog_marker = f"{ticket_id} [archived]" if archived else f"{ticket_id} pending"
    backlog_path.write_text(backlog_marker + "\n", encoding="utf-8")
    if with_plan:
        (flight_plans_path / "queued" / f"FP-20261026-{ticket_id}.md").write_text(
            "synthetic plan\n", encoding="utf-8"
        )
    return index_path, backlog_path, flight_plans_path


def test_vivo_row_reconciles_when_ticket_and_queued_plan_are_alive(
    tmp_path: Path,
) -> None:
    """A live ticket and queued plan keep a synthetic VIVO row valid."""
    index_path, backlog_path, flight_plans_path = write_synthetic_fixture(tmp_path)

    assert reconcile_index_row(index_path, backlog_path, flight_plans_path) == "VIVO"


def test_archived_tickets_reconcile_as_stale(tmp_path: Path) -> None:
    """An archived ticket cannot support a VIVO row."""
    index_path, backlog_path, flight_plans_path = write_synthetic_fixture(
        tmp_path, archived=True
    )

    assert reconcile_index_row(index_path, backlog_path, flight_plans_path) == "STALE"


def test_missing_queued_plan_reconciles_as_stale(tmp_path: Path) -> None:
    """A live ticket without a queued or in-flight plan is stale."""
    index_path, backlog_path, flight_plans_path = write_synthetic_fixture(
        tmp_path, with_plan=False
    )

    assert reconcile_index_row(index_path, backlog_path, flight_plans_path) == "STALE"


@pytest.mark.parametrize(
    "prompt_name", ["orchestrator_session_bootstrap_design.md", "backlog_triage.md"]
)
def test_canonical_prompts_define_registry_states_and_reconciliation(
    prompt_name: str,
) -> None:
    """Both production prompts expose the complete registry vocabulary."""
    prompt_path = Path(__file__).resolve().parents[2] / "prompts" / prompt_name
    prompt = prompt_path.read_text(encoding="utf-8")

    for literal in (
        "REGISTRO",
        "VIVO",
        "FLOWN",
        "SUPERSEDED",
        "MUERTO",
        "NO_EJECUTABLE",
    ):
        assert literal in prompt
