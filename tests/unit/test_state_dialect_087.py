"""Tests for WOT-2026-087 STATE.md dialect parsing and consumers."""

from __future__ import annotations

from unittest.mock import patch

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
