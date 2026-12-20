"""Tests for WOT-2026-087 STATE.md dialect parsing and consumers."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from bus.state_dialect import StateProjection, parse_state_projection


def test_parse_machine_dialect() -> None:
    projection = parse_state_projection(
        "ACTIVE_TICKET: WOT-2026-100a\nSTATUS: IN_PROGRESS\n"
    )

    assert projection == StateProjection("WOT-2026-100a", "IN_PROGRESS")


def test_parse_bold_dialects_cleans_markers_and_spaces() -> None:
    projection = parse_state_projection(
        "- **Plan Activo:** ** WP-999 **\n- **Estado actual:** ** IN_PROGRESS **\n"
    )
    id_projection = parse_state_projection(
        "- **ID:** WOT-2026-049b\n- **Estado actual:** IN_PROGRESS\n"
    )

    assert projection == StateProjection("WP-999", "IN_PROGRESS")
    assert id_projection == StateProjection("WOT-2026-049b", "IN_PROGRESS")


def test_parse_plain_and_heading_dialects_without_plain_plan_ticket() -> None:
    projection = parse_state_projection(
        "# State - WP-2026-145\nEstado actual: IN_PROGRESS\n"
    )
    plain_plan = parse_state_projection(
        "Plan Activo: WP-2026-145\nEstado actual: IN_PROGRESS\n"
    )

    assert projection == StateProjection("WP-2026-145", "IN_PROGRESS")
    assert plain_plan == StateProjection(None, "IN_PROGRESS")


def test_parse_field_precedence_is_independent() -> None:
    projection = parse_state_projection(
        "ACTIVE_TICKET: WOT-2026-100a\n"
        "STATUS: READY_FOR_REVIEW\n"
        "- **Plan Activo:** WOT-2026-100b\n"
        "- **Estado actual:** COMPLETED\n"
        "Estado actual: IN_PROGRESS\n"
        "# State - WOT-2026-100c\n"
    )

    assert projection == StateProjection("WOT-2026-100a", "READY_FOR_REVIEW")


def test_parse_empty_absent_sentinel_bom_and_crlf_values() -> None:
    empty = parse_state_projection("STATUS:\n")
    absent = parse_state_projection("")
    sentinel = parse_state_projection("ACTIVE_TICKET: -\nSTATUS: unknown\n")
    bom_crlf = parse_state_projection(
        "\ufeffACTIVE_TICKET: WOT-2026-100a\r\nSTATUS: COMPLETED\r\n"
    )

    assert empty == StateProjection(None, None)
    assert absent == StateProjection(None, None)
    assert sentinel == StateProjection("-", "unknown")
    assert bom_crlf == StateProjection("WOT-2026-100a", "COMPLETED")


def test_state_projection_is_immutable() -> None:
    projection = parse_state_projection("STATUS: IN_PROGRESS\n")

    try:
        projection.status = "COMPLETED"
    except (AttributeError, TypeError):
        pass
    else:
        raise AssertionError("StateProjection must be immutable")


def test_local_audit_parsea_state_formato_maquina(tmp_path) -> None:
    """d-07: machine STATE.md must beat a missing work_plan fallback."""
    collab_dir = tmp_path / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True)
    (collab_dir / "STATE.md").write_text(
        "ACTIVE_TICKET: WOT-2026-100a\nSTATUS: IN_PROGRESS\n",
        encoding="utf-8",
    )

    from scripts import local_audit

    with patch.object(local_audit, "COLLAB_DIR", collab_dir):
        assert local_audit.get_active_state() == {
            "plan": "WOT-2026-100a",
            "status": "IN_PROGRESS",
        }


def test_local_audit_falls_back_for_sentinel_and_preserves_bold(tmp_path) -> None:
    collab_dir = tmp_path / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True)
    work_plan = collab_dir / "work_plan.md"
    work_plan.write_text(
        "## WP-2026-099z: Existing plan\n"
        "- **ID:** WP-2026-099z\n"
        "- **Estado:** COMPLETED\n",
        encoding="utf-8",
    )
    state_file = collab_dir / "STATE.md"
    state_file.write_text("ACTIVE_TICKET: -\nSTATUS: IDLE\n", encoding="utf-8")

    from scripts import local_audit

    with patch.object(local_audit, "COLLAB_DIR", collab_dir):
        assert local_audit.get_active_state() == {
            "plan": "WP-2026-099z",
            "status": "COMPLETED",
        }

    state_file.write_text(
        "- **Plan Activo:** ** WP-999 **\n- **Estado actual:** IN_PROGRESS\n",
        encoding="utf-8",
    )
    with patch.object(local_audit, "COLLAB_DIR", collab_dir):
        assert local_audit.get_active_state() == {
            "plan": "WP-999",
            "status": "IN_PROGRESS",
        }


@pytest.mark.parametrize(
    ("content", "ticket", "status"),
    [
        (
            "ACTIVE_TICKET: WOT-2026-100a\nSTATUS: IN_PROGRESS\n",
            "WOT-2026-100a",
            "IN_PROGRESS",
        ),
        (
            "- **Plan Activo:** ** WOT-2026-100a **\n"
            "- **Estado actual:** ** IN_PROGRESS **\n",
            "WOT-2026-100a",
            "IN_PROGRESS",
        ),
        (
            "# State - WOT-2026-100a\nEstado actual: IN_PROGRESS\n",
            "WOT-2026-100a",
            "IN_PROGRESS",
        ),
        (
            "# STATE - Snapshot Operativo\n"
            "- **ID:** WOT-2026-100a\n"
            "- **Estado actual:** IN_PROGRESS\n",
            "WOT-2026-100a",
            "IN_PROGRESS",
        ),
    ],
)
def test_state_projection_probe_consumes_all_supported_dialects(
    content: str, ticket: str, status: str
) -> None:
    from scripts.state_projection_probe import (
        _extract_state_from_projection,
        _state_projection_matches_ticket,
    )

    assert _state_projection_matches_ticket(content, ticket)
    assert _extract_state_from_projection(content) == status


def test_state_projection_probe_rejects_other_ticket_and_plain_plan() -> None:
    from scripts.state_projection_probe import (
        _extract_state_from_projection,
        _state_projection_matches_ticket,
    )

    other_ticket = "# State - WOT-2026-145\nEstado actual: IN_PROGRESS\n"
    plain_plan = "Plan Activo: WOT-2026-145\n"

    assert not _state_projection_matches_ticket(other_ticket, "WOT-2026-100a")
    assert _extract_state_from_projection(other_ticket) == "IN_PROGRESS"
    assert not _state_projection_matches_ticket(plain_plan, "WOT-2026-145")
    assert _extract_state_from_projection(plain_plan) is None


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            "ACTIVE_TICKET: WOT-2026-100a\nSTATUS: IN_PROGRESS\n",
            ("WOT-2026-100a", "IN_PROGRESS"),
        ),
        (
            "- **Plan Activo:** WOT-2026-100a\n- **Estado actual:** IN_PROGRESS\n",
            ("WOT-2026-100a", "IN_PROGRESS"),
        ),
        (
            "# State - WOT-2026-100a\nEstado actual: IN_PROGRESS\n",
            ("WOT-2026-100a", "IN_PROGRESS"),
        ),
        (
            "# STATE - Snapshot Operativo\n"
            "- **ID:** WOT-2026-100a\n"
            "- **Estado actual:** IN_PROGRESS\n",
            ("WOT-2026-100a", "IN_PROGRESS"),
        ),
    ],
)
def test_check_backlog_contract_reads_all_dialects(
    tmp_path, content: str, expected
) -> None:
    from scripts import check_backlog_contract as cbc

    root = _write_state(tmp_path=tmp_path, content=content)
    assert cbc._read_active_ticket(root) == expected
    assert not hasattr(cbc, "_ACTIVE_TICKET_RE")
    assert not hasattr(cbc, "_STATUS_RE")


@pytest.mark.parametrize("sentinel", ["-", "unknown", "None", "NONE", "N/A", "n/a"])
def test_check_backlog_contract_preserves_all_sentinels_as_absence(
    tmp_path, sentinel: str
) -> None:
    from scripts import check_backlog_contract as cbc

    root = tmp_path
    state_path = root / ".agent" / "collaboration" / "STATE.md"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        f"ACTIVE_TICKET: {sentinel}\nSTATUS: IN_PROGRESS\n", encoding="utf-8"
    )

    assert cbc._read_active_ticket(root) == (None, None)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("ACTIVE_TICKET: WOT-2026-100a\nSTATUS: IN_PROGRESS\n", "IN_PROGRESS"),
        (
            "- **Plan Activo:** WOT-2026-100a\n- **Estado actual:** IN_PROGRESS\n",
            "IN_PROGRESS",
        ),
        ("# State - WOT-2026-100a\nEstado actual: IN_PROGRESS\n", "IN_PROGRESS"),
        (
            "# STATE - Snapshot Operativo\n"
            "- **ID:** WOT-2026-100a\n"
            "- **Estado actual:** IN_PROGRESS\n",
            "IN_PROGRESS",
        ),
    ],
)
def test_publish_ready_reads_all_dialects(
    tmp_path, content: str, expected: str
) -> None:
    from scripts import check_destino_publish_ready as publish_ready

    state_path = tmp_path / ".agent" / "collaboration" / "STATE.md"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(content, encoding="utf-8")

    assert publish_ready._read_status(tmp_path) == expected


@pytest.mark.parametrize(
    "state_content",
    [
        None,
        "ACTIVE_TICKET: WOT-2026-100a\n",
    ],
    ids=["state-file-absent", "state-file-without-status"],
)
def test_publish_ready_returns_unknown_when_state_or_status_is_absent(
    tmp_path, state_content: str | None
) -> None:
    from scripts import check_destino_publish_ready as publish_ready

    if state_content is not None:
        state_path = tmp_path / ".agent" / "collaboration" / "STATE.md"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(state_content, encoding="utf-8")

    assert publish_ready._read_status(tmp_path) == "UNKNOWN"


def _write_state(tmp_path, content: str):
    """Create a temporary collaboration STATE.md for consumer tests."""
    state_path = tmp_path / ".agent" / "collaboration" / "STATE.md"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(content, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "content",
    [
        "ACTIVE_TICKET: WOT-2026-045e\nSTATUS: IN_PROGRESS\n",
        "- **Plan Activo:** WOT-2026-045e\n- **Estado actual:** IN_PROGRESS\n",
        "# State - WOT-2026-045e\nEstado actual: IN_PROGRESS\n",
        "# STATE - Snapshot Operativo\n"
        "- **ID:** WOT-2026-045e\n"
        "- **Estado actual:** IN_PROGRESS\n",
    ],
)
def test_builder_relaunch_detects_all_ticket_mismatches(tmp_path, content: str) -> None:
    from bus.builder_relaunch import _verify_relaunch_topology

    collab = tmp_path / ".agent" / "collaboration"
    runtime = tmp_path / ".agent" / "runtime"
    collab.mkdir(parents=True)
    (runtime / "events").mkdir(parents=True)
    (collab / "work_plan.md").write_text("work plan\n", encoding="utf-8")
    (collab / "TURN.md").write_text("turn\n", encoding="utf-8")
    state_path = collab / "STATE.md"
    state_path.write_text(content, encoding="utf-8")

    valid, message = _verify_relaunch_topology(
        tmp_path,
        collab,
        runtime,
        state_path,
        collab / "TURN.md",
        collab / "work_plan.md",
        "WOT-2026-100a",
    )

    assert not valid
    assert "Ticket mismatch" in message
    assert "WOT-2026-045e" in message


def test_builder_relaunch_preserves_raw_sentinel_mismatch(tmp_path) -> None:
    from bus.builder_relaunch import _verify_relaunch_topology

    collab = tmp_path / ".agent" / "collaboration"
    runtime = tmp_path / ".agent" / "runtime"
    collab.mkdir(parents=True)
    (runtime / "events").mkdir(parents=True)
    (collab / "work_plan.md").write_text("work plan\n", encoding="utf-8")
    (collab / "TURN.md").write_text("turn\n", encoding="utf-8")
    state_path = collab / "STATE.md"
    state_path.write_text("ACTIVE_TICKET: -\nSTATUS: IDLE\n", encoding="utf-8")

    valid, message = _verify_relaunch_topology(
        tmp_path,
        collab,
        runtime,
        state_path,
        collab / "TURN.md",
        collab / "work_plan.md",
        "WOT-2026-100a",
    )

    assert not valid
    assert "STATE.md says -" in message


def test_builder_relaunch_allows_missing_state_projection(tmp_path) -> None:
    from bus.builder_relaunch import _verify_relaunch_topology

    collab = tmp_path / ".agent" / "collaboration"
    runtime = tmp_path / ".agent" / "runtime"
    collab.mkdir(parents=True)
    (runtime / "events").mkdir(parents=True)
    work_plan = collab / "work_plan.md"
    turn = collab / "TURN.md"
    work_plan.write_text("work plan\n", encoding="utf-8")
    turn.write_text("turn\n", encoding="utf-8")

    assert _verify_relaunch_topology(
        tmp_path, collab, runtime, collab / "STATE.md", turn, work_plan, "WOT-2026-100a"
    ) == (True, "")


@pytest.mark.parametrize(
    "state_content",
    [
        pytest.param(
            "- **Plan Activo:** WOT-2026-045e\n- **Estado actual:** IN_PROGRESS\n",
            id="T2-bold",
        ),
        pytest.param(
            "# State - WOT-2026-045e\nEstado actual: IN_PROGRESS\n",
            id="T4-plain",
        ),
        pytest.param(
            "# STATE - Snapshot Operativo\n"
            "- **ID:** WOT-2026-045e\n"
            "- **Estado actual:** IN_PROGRESS\n",
            id="T5-snapshot-heading",
        ),
    ],
)
def test_agent_controller_bootstrap_mismatch_reads_t2_t4_t5_legacy_states(
    state_content: str,
) -> None:
    """d-13: T2, T4, and T5 legacy dialects all expose the mismatch ticket."""
    import agent_controller

    result = agent_controller._check_bootstrap_mismatch(
        "**ID:** WOT-2026-100a\n",
        state_content,
    )

    assert len(result) == 1
    assert "WOT-2026-045e" in result[0]


@pytest.mark.parametrize(
    "content",
    [
        "STATUS: COMPLETED\n",
        "- **Estado actual:** COMPLETED\n",
        "Estado actual: COMPLETED\n",
        "# STATE - Snapshot Operativo\n"
        "- **ID:** WOT-2026-100a\n"
        "- **Estado actual:** COMPLETED\n",
    ],
)
def test_agent_controller_terminal_status_reads_all_dialects(content: str) -> None:
    import agent_controller

    assert agent_controller._state_status_is_terminal(content)


@pytest.mark.parametrize(
    "content", ["STATUS: IN_PROGRESS\n", "", "Plan Activo: WOT-2026-100a\n"]
)
def test_agent_controller_terminal_status_rejects_non_terminal_or_absent(
    content: str,
) -> None:
    import agent_controller

    assert not agent_controller._state_status_is_terminal(content)


def test_agent_controller_projection_consistency_reads_legacy_status(
    monkeypatch, tmp_path
) -> None:
    import agent_controller

    event = MagicMock()
    event.to_dict.return_value = {
        "event_type": "STATE_CHANGED",
        "payload": {"to_state": "COMPLETED"},
    }
    fake_bus = MagicMock()
    fake_bus.read_events.return_value = [event]
    state_file = tmp_path / "STATE.md"
    exec_log = tmp_path / "execution_log.md"
    state_file.write_text(
        "- **Plan Activo:** WOT-2026-100a\n- **Estado actual:** COMPLETED\n",
        encoding="utf-8",
    )
    exec_log.write_text("- **Estado:** COMPLETED\n", encoding="utf-8")
    monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
    monkeypatch.setattr(agent_controller, "event_bus", fake_bus)
    monkeypatch.setattr(agent_controller, "STATE_FILE", state_file)
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)

    assert agent_controller._assert_bus_projection_consistency("WOT-2026-100a") == []
    assert not hasattr(agent_controller, "_STATE_STATUS_RE")
