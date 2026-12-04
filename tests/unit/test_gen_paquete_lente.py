"""Tests for the deterministic exploratory lens package generator."""

import pytest
from scripts.flight.gen_paquete_lente import (
    MAX_INLINE_BYTES,
    build_exploration_command,
    generate_package,
)


SECTIONS = {
    "cambio": "Cambio propuesto",
    "ficha": "Ficha WOT-2026-088t",
    "matriz": "| id | comprobacion |\n|---|---|",
    "extractos": "extracto canonico",
}


def test_generate_package_is_deterministic_and_has_four_sections():
    """WOT-2026-088t t-01: every required section appears once and stably."""
    first = generate_package(SECTIONS)
    second = generate_package(dict(reversed(SECTIONS.items())))

    assert first == second
    assert [line for line in first.splitlines() if line.startswith("## ")] == [
        "## cambio",
        "## ficha",
        "## matriz",
        "## extractos",
    ]


def test_missing_section_fails_closed():
    """WOT-2026-088t t-01: deleting a section is a hard error."""
    incomplete = dict(SECTIONS)
    del incomplete["matriz"]

    with pytest.raises(ValueError, match="matriz"):
        generate_package(incomplete)


def test_inline_boundary_is_measured_in_utf8_bytes(tmp_path):
    """WOT-2026-088t t-02: 15000 inline, 15001 requires a file."""
    at_limit = dict(SECTIONS, cambio="a" * MAX_INLINE_BYTES)
    assert "file:" not in generate_package(at_limit)

    over_limit = dict(SECTIONS, cambio="a" * (MAX_INLINE_BYTES + 1))
    with pytest.raises(ValueError, match="fichero"):
        generate_package(over_limit)

    source = tmp_path / "cambio.txt"
    source.write_text(over_limit["cambio"], encoding="utf-8")
    rendered = generate_package(over_limit, section_files={"cambio": source})
    assert f"file: {source}" in rendered
    assert over_limit["cambio"] not in rendered

    utf8_at_limit = dict(SECTIONS, cambio="ñ" * (MAX_INLINE_BYTES // 2))
    assert "file:" not in generate_package(utf8_at_limit)
    utf8_over_limit = dict(SECTIONS, cambio="ñ" * (MAX_INLINE_BYTES // 2 + 1))
    with pytest.raises(ValueError, match="fichero"):
        generate_package(utf8_over_limit)


def test_exploracion_command_has_no_government_nonce_or_phase():
    """WOT-2026-088t t-03: IM command is exploratory and non-governmental."""
    command = build_exploration_command("payload.md", "WOT-2026-088t")

    assert "--task-type exploracion" in command
    assert "--challenge-nonce" not in command
    assert "--phase" not in command


def test_exploracion_command_rejects_argument_injection_in_ticket():
    """WOT-2026-088t t-03: ticket text cannot add command-line options."""
    with pytest.raises(
        ValueError, match=r"ticket invalido: 'WOT-2026-088t --phase MANAGER_REVIEW'"
    ):
        build_exploration_command("payload.md", "WOT-2026-088t --phase MANAGER_REVIEW")


def test_large_section_without_route_is_rejected_even_if_other_sections_fit():
    """WOT-2026-088t t-02: a large payload cannot silently become inline."""
    sections = dict(SECTIONS, extractos="x" * (MAX_INLINE_BYTES + 1))

    with pytest.raises(ValueError, match="extractos"):
        generate_package(sections)
