"""Tests for the WOT-2026-066u backlog acceptance contract."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.prefix_resolver import ticket_prefix_alternation


PROJECT_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = PROJECT_ROOT / "scripts" / "check_backlog_contract.py"

_spec = importlib.util.spec_from_file_location("check_backlog_contract", MODULE_PATH)
cbc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cbc)


@pytest.fixture(autouse=True)
def _wot_prefix_env(tmp_path: Path):
    """Set the destination ticket prefix used by the real validator."""
    cfg = tmp_path / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": "WOT"}), encoding="utf-8"
    )
    cbc.bind_ticket_prefix(ticket_prefix_alternation("WOT"))


def _write_archive_row(tmp_path: Path, row: str) -> None:
    """Write one archive row into the temporary destination contract."""
    archive = tmp_path / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text(row + "\n", encoding="utf-8")


def test_066u_declaration_line_has_8_anchors() -> None:
    """The contract declaration is unique, positioned, and complete."""
    declaration = "Evidencia de aceptacion (WOT-2026-066u):"
    anchors = [
        "Evidencia de aceptacion (WOT-2026-066u):",
        "acredita ENTREGA, no ACEPTACION",
        "no se exige evidencia de aceptacion",
        "MANAGER_REVIEW",
        "no es requisito ni sustituto",
        "ninguna review futura",
        "blocker",
        "retro-rellenar",
    ]
    lines = (
        (PROJECT_ROOT / ".agent" / "rules" / "common" / "session_artifacts.md")
        .read_text(encoding="utf-8")
        .splitlines()
    )

    hits = [index for index, line in enumerate(lines) if declaration in line]
    assert len(hits) == 1
    declaration_index = hits[0]
    declaration_line = lines[declaration_index]
    assert declaration_line.startswith("- **" + declaration + "**")
    assert all(anchor in declaration_line for anchor in anchors)

    transfer_index = next(
        index
        for index, line in enumerate(lines)
        if "es un TRASPASO entre DOS superficies" in line
    )
    consolidation_index = next(
        index for index, line in enumerate(lines) if line.startswith("- **Consolidaci")
    )
    assert transfer_index < declaration_index < consolidation_index
    assert not any(
        line.startswith("## ") for line in lines[transfer_index + 1 : declaration_index]
    )


def test_066u_completed_with_commit_without_review_marker_passes(
    tmp_path: Path,
) -> None:
    """Landing evidence passes without a review marker."""
    _write_archive_row(
        tmp_path,
        "| Media | WOT-2026-901a | titulo | motor/scope | completed | - | - | commit:abc1234 |",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_066u_completed_with_commit_and_manager_review_passes(tmp_path: Path) -> None:
    """Landing evidence and a review marker pass together."""
    _write_archive_row(
        tmp_path,
        "| Media | WOT-2026-901b | titulo | motor/scope | completed | - | MANAGER_REVIEW APROBADO | commit:abc1234 |",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_066u_completed_with_only_manager_review_is_violation(tmp_path: Path) -> None:
    """A review marker does not substitute for landing evidence."""
    _write_archive_row(
        tmp_path,
        "| Media | WOT-2026-901b | titulo | motor/scope | completed | - | MANAGER_REVIEW APROBADO | - |",
    )
    errors = cbc.validate_archive_landing_evidence(tmp_path)
    assert len(errors) == 1
    assert "no landing evidence" in errors[0]
    assert "WOT-2026-901b" in errors[0]


def test_066u_completed_without_landing_nor_review_is_violation(tmp_path: Path) -> None:
    """A terminal row without landing evidence is rejected."""
    _write_archive_row(
        tmp_path,
        "| Media | WOT-2026-901c | titulo | motor/scope | completed | - | - | - |",
    )
    errors = cbc.validate_archive_landing_evidence(tmp_path)
    assert len(errors) == 1
    assert "no landing evidence" in errors[0]
    assert "WOT-2026-901c" in errors[0]
