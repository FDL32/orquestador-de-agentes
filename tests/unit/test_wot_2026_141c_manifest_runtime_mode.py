"""Contract tests for the WOT-2026-141c runtime-mode manifest rule."""

from __future__ import annotations

from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = (
    ROOT / "prompts" / "vuelo_pilares_templates" / "MANIFIESTO_ARRANQUE_ROLES.md"
)
SECTION_F_HEADER = "## F) Paquetes por rol"
CO_HEADER = "### CO"
TR_HEADER = "### TR"
RUNTIME_MODE_LINE = (
    "no pasar runtimeMode a delegate_task/t3_thread_launch/create_threads al lanzar "
    "lentes o subagentes; el material de las lentes vive dentro del worktree propio "
    "de la sesion, en ruta relativa"
)


def _first_exact_line_index(lines: list[str], target: str) -> int:
    """Return the first line index matching a target by exact equality.

    Before: ``lines`` is the in-memory manifest and ``target`` is one required
        heading.
    During: scan each line and compare it with ``target`` using exact equality.
    After: return the first matching zero-based index or fail explicitly.
    """
    for index, line in enumerate(lines):
        if line == target:
            return index
    raise AssertionError(f"missing exact line: {target!r}")


def _assert_n01_runtime_mode_line(manifest: str) -> None:
    """Assert that the complete runtime-mode rule is present.

    Before: ``manifest`` is a real or in-memory manifest candidate.
    During: require the complete literal rule, including all three tools and the
        relative-path requirement.
    After: n-01 accepts only the complete normative line.
    """
    assert RUNTIME_MODE_LINE in manifest, "n-01: complete runtime-mode line is absent"


def _assert_n02_unique_and_adjacent(manifest: str) -> None:
    """Assert uniqueness and adjacency after the exact F-section header.

    Before: ``manifest`` is a real or mutated manifest candidate.
    During: locate F by exact line equality, count exact rule lines, and inspect
        the immediately following line.
    After: n-02 accepts one rule line directly after F and rejects duplicates or
        zero matches.
    """
    lines = manifest.splitlines()
    section_index = _first_exact_line_index(lines, SECTION_F_HEADER)
    occurrences = [
        index for index, line in enumerate(lines) if line == RUNTIME_MODE_LINE
    ]
    assert len(occurrences) == 1, (
        "n-02: runtime-mode line must have exactly one exact-line occurrence"
    )
    assert section_index + 1 < len(lines)
    assert lines[section_index + 1] == RUNTIME_MODE_LINE, (
        "n-02: runtime-mode line must immediately follow section F"
    )


def _assert_n03_rule_precedes_first_co(manifest: str) -> None:
    """Assert that the rule precedes the first exact CO heading.

    Before: ``manifest`` is a real or mutated manifest candidate.
    During: locate the rule and the first ``### CO`` by exact line equality.
    After: n-03 accepts only a rule positioned before the first CO section.
    """
    lines = manifest.splitlines()
    runtime_index = _first_exact_line_index(lines, RUNTIME_MODE_LINE)
    first_co_index = _first_exact_line_index(lines, CO_HEADER)
    assert runtime_index < first_co_index, (
        "n-03 POSICION: runtime-mode line must precede the first exact CO heading"
    )


def test_n01_complete_runtime_mode_rule_is_present() -> None:
    """n-01: the real manifest contains the complete runtime-mode rule.

    Before: load the checked-in manifest from the repository root.
    During: assert the full literal line, then remove each required tool in
        memory and prove that every mutant is rejected.
    After: the complete rule is required and each M1 mutant is red.
    """
    manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    _assert_n01_runtime_mode_line(manifest)

    for tool_name in ("delegate_task", "t3_thread_launch", "create_threads"):
        mutant = manifest.replace(tool_name, "", 1)
        with pytest.raises(AssertionError):
            _assert_n01_runtime_mode_line(mutant)


def test_n02_rule_is_unique_and_follows_section_f() -> None:
    """n-02: one rule line follows the exact F-section header.

    Before: load the checked-in manifest and split it into in-memory lines.
    During: verify exact uniqueness and adjacency, then exercise duplicate and
        deletion mutants without writing either mutant to disk.
    After: M2 and M6 are rejected while the real manifest remains unchanged.
    """
    manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    _assert_n02_unique_and_adjacent(manifest)

    lines = manifest.splitlines()
    tr_index = _first_exact_line_index(lines, TR_HEADER)
    lines.insert(tr_index + 1, RUNTIME_MODE_LINE)
    duplicate_mutant = "\n".join(lines) + "\n"
    with pytest.raises(AssertionError):
        _assert_n02_unique_and_adjacent(duplicate_mutant)

    deleted_mutant = (
        "\n".join(line for line in manifest.splitlines() if line != RUNTIME_MODE_LINE)
        + "\n"
    )
    with pytest.raises(AssertionError):
        _assert_n02_unique_and_adjacent(deleted_mutant)


def test_n03_rule_precedes_first_co_and_rejects_misplacement() -> None:
    """n-03: the rule is before the first CO heading, not merely unique.

    Before: load the real manifest and locate headings by exact line equality.
    During: move the rule after CO and then leave one copy only in TR; verify
        both mutants fail specifically on the position assertion.
    After: the real placement passes and M3a/M3b are red for POSICION.
    """
    manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    _assert_n03_rule_precedes_first_co(manifest)

    lines = [line for line in manifest.splitlines() if line != RUNTIME_MODE_LINE]
    co_index = _first_exact_line_index(lines, CO_HEADER)
    lines.insert(co_index + 1, RUNTIME_MODE_LINE)
    after_co_mutant = "\n".join(lines) + "\n"
    with pytest.raises(AssertionError, match="POSICION"):
        _assert_n03_rule_precedes_first_co(after_co_mutant)

    lines = [line for line in manifest.splitlines() if line != RUNTIME_MODE_LINE]
    tr_index = _first_exact_line_index(lines, TR_HEADER)
    lines.insert(tr_index + 1, RUNTIME_MODE_LINE)
    only_tr_mutant = "\n".join(lines) + "\n"
    assert only_tr_mutant.splitlines().count(RUNTIME_MODE_LINE) == 1
    with pytest.raises(AssertionError, match="POSICION"):
        _assert_n03_rule_precedes_first_co(only_tr_mutant)


def test_n04_manifest_encoding_is_clean() -> None:
    """n-04: the real manifest is valid UTF-8 with clean line endings.

    Before: read the manifest as raw bytes from its checked-in path.
    During: validate UTF-8, reject a BOM and carriage returns, and require a
        final newline.
    After: the manifest satisfies the byte-level encoding contract.
    """
    raw = MANIFEST_PATH.read_bytes()
    raw.decode("utf-8")
    assert raw[:3] != b"\xef\xbb\xbf"
    assert raw.count(b"\r") == 0
    assert raw.endswith(b"\n")
