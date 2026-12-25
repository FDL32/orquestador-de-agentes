"""Hermetic contract tests for WOT-2026-090a backlog prose extraction.

Before: each test creates only a small destination fixture under ``tmp_path``.
During: the atomic admission script, draft validator, backlog lint, and
consumer parser are exercised through their public module APIs.
After: no test mutates the real destination or requires network access.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import (
    backlog_admit_atomic as baa,
    check_backlog_contract as cbc,
    validate_contract_formation as vcf,
)
from scripts.backlog_db_compare import load_contracts


HEADER = (
    "# Backlog\n\n"
    "## Vista rapida\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|-----------|--------|--------|-------|--------|------------|--------|--------------|\n"
)


def _project(tmp_path: Path, rows: str = "") -> Path:
    """Create a minimal destination fixture.

    Before: ``tmp_path`` is an isolated pytest directory.
    During: the live backlog and contract destinations are created.
    After: the returned root contains no runtime state outside the fixture.
    """
    collab = tmp_path / ".agent" / "collaboration"
    planning = tmp_path / ".agent" / "planning"
    collab.mkdir(parents=True)
    planning.mkdir(parents=True)
    (collab / "backlog.md").write_text(HEADER + rows, encoding="utf-8", newline="\n")
    (planning / "ticket_contracts.md").write_text(
        "# Ticket contracts\n", encoding="utf-8", newline="\n"
    )
    return tmp_path


def _row(ticket_id: str, title: str | None = None, origin: str = "2099-01-01") -> str:
    """Return one valid eight-column live-queue row.

    Before: ``ticket_id`` is a canonical synthetic ticket id.
    During: the short title is embedded in the row's title cell.
    After: the result is one LF-terminated markdown row.
    """
    title = title or (
        f"Alta de {ticket_id}; deliverable_type: code; "
        f"Contrato: ticket_contracts.md#{ticket_id} (draft); "
        f"Historial: ticket_history/{ticket_id}.md"
    )
    return f"| Media | {ticket_id} | {title} | motor | pending | - | {origin} | - |\n"


def _payloads(tmp_path: Path, ticket_id: str) -> tuple[Path, Path, Path]:
    """Create row, contract, and history payload files for one admission.

    Before: the ticket id is not present in the destination fixture.
    During: payloads use the C-1/C-2 references and labels.
    After: three source files are ready for the atomic CLI.
    """
    suffix = ticket_id.split("-")[-1].upper()
    row_file = tmp_path / "row.md"
    contract_file = tmp_path / "contract.md"
    history_file = tmp_path / "history.md"
    row_file.write_text(_row(ticket_id), encoding="utf-8", newline="\n")
    contract_file.write_text(
        f"## T-{suffix}-001 -- {ticket_id}: short title\n\n"
        f"**ticket_id:** {ticket_id}\n"
        "**status:** draft\n"
        "**Premise:** provisional premise\n"
        "**DoD:** provisional definition of done\n"
        "**Depende de:** -\n",
        encoding="utf-8",
        newline="\n",
    )
    history_file.write_text(
        f"# Admission history for {ticket_id}\n\nDEDUPE: NUEVA\n",
        encoding="utf-8",
        newline="\n",
    )
    return row_file, contract_file, history_file


def _admit(root: Path, ticket_id: str) -> int:
    """Run the production admission entry point against a fixture.

    Before: payloads and destination files are present and non-duplicated.
    During: ``backlog_admit_atomic.main`` performs all preconditions/writes.
    After: the actual CLI return code is returned to the test.
    """
    row_file, contract_file, history_file = _payloads(root, ticket_id)
    return baa.main(
        [
            "--project-root",
            str(root),
            "--ticket-id",
            ticket_id,
            "--row-file",
            str(row_file),
            "--contract-file",
            str(contract_file),
            "--history-file",
            str(history_file),
        ]
    )


def _admit_payloads(
    root: Path, ticket_id: str, payloads: tuple[Path, Path, Path]
) -> int:
    """Run the production entry point with already-mutated payload files."""
    row_file, contract_file, history_file = payloads
    return baa.main(
        [
            "--project-root",
            str(root),
            "--ticket-id",
            ticket_id,
            "--row-file",
            str(row_file),
            "--contract-file",
            str(contract_file),
            "--history-file",
            str(history_file),
        ]
    )


def _destinations(root: Path, ticket_id: str) -> tuple[Path, Path, Path]:
    """Return the three destination paths used by the atomic admission."""
    collab = root / ".agent" / "collaboration"
    return (
        collab / "backlog.md",
        root / ".agent" / "planning" / "ticket_contracts.md",
        collab / "ticket_history" / f"{ticket_id}.md",
    )


def _draft_errors(content: str, tmp_path: Path) -> list[str]:
    """Validate one synthetic ticket-contract document and render its errors."""
    path = tmp_path / "ticket_contracts.md"
    path.write_text(content, encoding="utf-8", newline="\n")
    result = vcf.VResult()
    vcf.validate_ticket_contracts(str(path), result)
    return [f"{error.field_}::{error.reason}" for error in result.errors]


def test_d01_d02_d11_atomic_admission_emits_references_draft_and_mappable_block(
    tmp_path: Path,
) -> None:
    """A successful admission increments the reference and emits all artifacts."""
    root = _project(tmp_path, _row("WOT-2026-900a"))
    ticket_id = "WOT-2026-900b"
    backlog = root / ".agent" / "collaboration" / "backlog.md"
    before = backlog.read_text(encoding="utf-8").count("Contrato: ticket_contracts.md#")

    assert _admit(root, ticket_id) == 0

    after_text = backlog.read_text(encoding="utf-8")
    assert after_text.count("Contrato: ticket_contracts.md#") == before + 1
    assert f"Contrato: ticket_contracts.md#{ticket_id}" in after_text
    assert f"Historial: ticket_history/{ticket_id}.md" in after_text

    contracts = root / ".agent" / "planning" / "ticket_contracts.md"
    errors = _draft_errors(contracts.read_text(encoding="utf-8"), tmp_path)
    assert errors == []
    history = root / ".agent" / "collaboration" / "ticket_history" / f"{ticket_id}.md"
    assert history.read_text(encoding="utf-8").strip()

    mapping, stats = load_contracts(contracts)
    assert stats.total == 1
    assert stats.inspected == 1
    assert stats.skipped == []
    assert ticket_id in mapping


def test_d01_d02_mutants_without_row_reference_or_draft_field_are_rejected(
    tmp_path: Path,
) -> None:
    """The two extracted destinations cannot be admitted with missing literals."""
    for mutant in ("row", "contract"):
        root = _project(tmp_path / mutant)
        ticket_id = "WOT-2026-900m" if mutant == "row" else "WOT-2026-900n"
        payloads = _payloads(root, ticket_id)
        if mutant == "row":
            payloads[0].write_text(
                _row(ticket_id).replace(
                    f"Contrato: ticket_contracts.md#{ticket_id} (draft); ", ""
                ),
                encoding="utf-8",
                newline="\n",
            )
        else:
            payloads[1].write_text(
                payloads[1]
                .read_text(encoding="utf-8")
                .replace("**Depende de:** -\n", ""),
                encoding="utf-8",
                newline="\n",
            )
        assert _admit_payloads(root, ticket_id, payloads) != 0
        assert not _destinations(root, ticket_id)[2].exists()


@pytest.mark.parametrize("failure_target", ["contract", "history"])
def test_d03_atomic_failure_rolls_back_all_three_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_target: str
) -> None:
    """Failure on write two or three restores exact original bytes."""
    root = _project(tmp_path)
    ticket_id = "WOT-2026-901a"
    _payloads(root, ticket_id)
    destinations = _destinations(root, ticket_id)
    original = {path: path.read_bytes() for path in destinations[:2]}
    original[destinations[2]] = None
    real_writer = baa._write_bytes

    def failing_writer(path: Path, data: bytes) -> None:
        if failure_target == "contract" and path == destinations[1]:
            raise OSError("synthetic contract write failure")
        if failure_target == "history" and path == destinations[2]:
            raise OSError("synthetic history write failure")
        real_writer(path, data)

    monkeypatch.setattr(baa, "_write_bytes", failing_writer)
    assert _admit(root, ticket_id) != 0
    assert destinations[0].read_bytes() == original[destinations[0]]
    assert destinations[1].read_bytes() == original[destinations[1]]
    assert not destinations[2].exists()


@pytest.mark.parametrize("location", ["backlog", "contract", "history"])
def test_d04_duplicate_id_rejected_without_writes(
    tmp_path: Path, location: str
) -> None:
    """An id already present on any destination is rejected before writes."""
    ticket_id = "WOT-2026-902a"
    root = _project(tmp_path)
    destinations = _destinations(root, ticket_id)
    if location == "backlog":
        destinations[0].write_text(_row(ticket_id), encoding="utf-8", newline="\n")
    elif location == "contract":
        destinations[1].write_text(
            f"## T-902A-001 -- {ticket_id}: duplicate\n\n"
            f"- **ticket_id:** {ticket_id}\n",
            encoding="utf-8",
            newline="\n",
        )
    else:
        destinations[2].parent.mkdir(parents=True)
        destinations[2].write_text("already exists\n", encoding="utf-8", newline="\n")
    before = {
        path: path.read_bytes() if path.exists() else None for path in destinations
    }

    assert _admit(root, ticket_id) != 0
    after = {
        path: path.read_bytes() if path.exists() else None for path in destinations
    }
    assert after == before


def test_d05_legacy_row_remains_accepted_and_warn_only(tmp_path: Path) -> None:
    """Old-format prose remains non-blocking and produces no hard error."""
    row = _row("WOT-2026-903a", "x" * 600 + " deliverable_type: code")
    warnings = cbc.validate_legacy_format([row])
    assert len(warnings) == 1
    root = _project(tmp_path, row)
    assert cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md") == []


def test_d06_new_long_prose_emits_one_legacy_format_warning() -> None:
    """New-format rows over the strict cutoff emit one named warning."""
    warnings = cbc.validate_legacy_format([_row("WOT-2026-900c", "x" * 600)])
    assert len(warnings) == 1
    assert "legacy-format" in warnings[0]
    assert "WOT-2026-900c" in warnings[0]


def test_d06_main_wires_legacy_format_warning_to_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI emits the legacy-format warning without changing rc."""
    ticket_id = "WOT-2026-900c"
    row = _row(ticket_id, "x" * 600 + " deliverable_type: code")
    root = _project(tmp_path, row)
    config = root / ".agent" / "config"
    config.mkdir(parents=True)
    (config / "motor_destination_link.json").write_text(
        '{"ticket_prefix": "WOT"}\n', encoding="utf-8", newline="\n"
    )

    assert cbc.main(["--project-root", str(root)]) == 0
    stderr = capsys.readouterr().err
    assert "legacy-format" in stderr
    assert ticket_id in stderr


def test_d07_short_or_reference_only_prose_does_not_warn() -> None:
    """The threshold is strict and reference text is excluded from prose."""
    short = _row("WOT-2026-900d", "x" * 400)
    referenced = _row(
        "WOT-2026-900e",
        "x" * 400
        + " Contrato: ticket_contracts.md#WOT-2026-900e (draft)"
        + " Historial: ticket_history/WOT-2026-900e.md",
    )
    assert cbc.validate_legacy_format([short, referenced]) == []


@pytest.mark.parametrize("origin", ["2000-01-01", "TR-1; vuelo; OD-1", "2026-12-19"])
def test_d08_legacy_or_cutoff_origin_never_warns(origin: str) -> None:
    """Rows at/before the cutoff or without an ISO date remain retrocompatible."""
    assert cbc.validate_legacy_format([_row("WOT-2026-900f", "x" * 600, origin)]) == []


def test_d09_new_minimal_draft_requires_each_of_four_fields(tmp_path: Path) -> None:
    """The four-field draft branch accepts the minimum and names each omission."""
    base = (
        "## T-900G-001 -- WOT-2026-900g: short\n\n"
        "**ticket_id:** WOT-2026-900g\n"
        "**status:** draft\n"
        "**Premise:** premise\n"
        "**DoD:** provisional dod\n"
        "**Depende de:** -\n"
    )
    assert _draft_errors(base, tmp_path) == []
    for label in ("Premise", "DoD", "Depende de"):
        mutant = base.replace(f"**{label}:**", f"**{label} omitido:**")
        errors = _draft_errors(mutant, tmp_path)
        assert any(label in error for error in errors)


def test_d10_legacy_draft_is_preserved_and_frozen_memory_rule_is_unchanged(
    tmp_path: Path,
) -> None:
    """Legacy rich drafts pass while frozen contracts retain the memory gate."""
    legacy = "## WOT-2026-900h\n\n**status:** draft\n" + "\n".join(
        f"- **{field}:** value" for field in vcf.TICKET_REQUIRED[1:]
    )
    assert _draft_errors(legacy, tmp_path) == []
    frozen = "## WOT-2026-900i\n\n**status:** frozen\n"
    errors = _draft_errors(frozen, tmp_path)
    assert any("memory_matrix" in error for error in errors)
    incomplete = (
        "## WOT-2026-900j\n\n**status:** draft\n"
        "**ticket_id:** WOT-2026-900j\n**Premise:** only premise\n"
    )
    assert _draft_errors(incomplete, tmp_path)


def test_d12_controller_consumable_fixture_has_no_formation_errors(
    tmp_path: Path,
) -> None:
    """An emitted draft is valid input to the contract-formation validator."""
    root = _project(tmp_path)
    ticket_id = "WOT-2026-900k"
    assert _admit(root, ticket_id) == 0
    errors = _draft_errors(
        (root / ".agent" / "planning" / "ticket_contracts.md").read_text(
            encoding="utf-8"
        ),
        tmp_path,
    )
    assert errors == []


def test_d13_fixture_is_utf8_without_bom_or_crlf(tmp_path: Path) -> None:
    """The atomic output uses clean UTF-8/LF bytes for all three artifacts."""
    root = _project(tmp_path)
    ticket_id = "WOT-2026-900l"
    assert _admit(root, ticket_id) == 0
    for path in _destinations(root, ticket_id):
        data = path.read_bytes()
        assert not data.startswith(b"\xef\xbb\xbf")
        assert b"\r" not in data


def test_d11_mutant_without_ticket_id_is_reported_as_skipped(tmp_path: Path) -> None:
    """The downstream mapper rejects a T-* block without explicit identity."""
    contracts = tmp_path / "ticket_contracts.md"
    contracts.write_text(
        "## T-900Z-001 -- WOT-2026-900z: no identity\n\n**status:** draft\n",
        encoding="utf-8",
        newline="\n",
    )
    mapping, stats = load_contracts(contracts)
    assert mapping == {}
    assert stats.total == 1
    assert stats.inspected == 0
    assert len(stats.skipped) == 1


@pytest.mark.parametrize(
    ("ticket_id", "row"),
    [
        (
            "WOT-2026-903a",
            r"| Media | WOT-2026-903a | Al\|ta deliverable_type: code; Contrato: ticket_contracts.md#WOT-2026-903a (draft); Historial: ticket_history/WOT-2026-903a.md | motor | pending | - | 2099-01-01 | - |",
        ),
        (
            "WOT-2026-903b",
            r"| Media | WOT-2026-903b | Al\|ta deliverable_type: code; Contrato: ticket_contracts.md#WOT-2026-903b (draft); Historial: ticket_history/WOT-2026-903b.md | pending | - | 2099-01-01 | - |",
        ),
    ],
)
def test_041m_admission_rejects_escaped_pipe_without_writing(
    tmp_path: Path,
    ticket_id: str,
    row: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The admission contract protects all destinations from escaped-pipe input."""
    root = _project(tmp_path)
    row_file, contract_file, history_file = _payloads(root, ticket_id)
    row_file.write_text(row + "\n", encoding="utf-8", newline="\n")
    destinations = _destinations(root, ticket_id)
    before = {
        path: path.read_bytes() if path.exists() else None for path in destinations
    }

    assert (
        _admit_payloads(root, ticket_id, (row_file, contract_file, history_file)) == 1
    )
    stderr = capsys.readouterr().err
    assert "escaped pipe" in stderr
    assert ticket_id in stderr
    assert "remove the pipe" in stderr
    for path in destinations:
        if before[path] is None:
            assert not path.exists()
        else:
            assert path.read_bytes() == before[path]


def test_041m_admission_accepts_plain_backslashes(tmp_path: Path) -> None:
    """The admission contract protects ordinary backslashes from false rejection."""
    root = _project(tmp_path)
    ticket_id = "WOT-2026-903c"
    row_file, contract_file, history_file = _payloads(root, ticket_id)
    title = r"Ruta C:\temp\x x" + "\\"
    row = (
        f"| Media | {ticket_id} | {title} | motor deliverable_type: code | "
        f"pending | - | Contrato: ticket_contracts.md#{ticket_id}; "
        f"Historial: ticket_history/{ticket_id}.md | - |\n"
    )
    row_file.write_text(row, encoding="utf-8", newline="\n")

    assert (
        _admit_payloads(root, ticket_id, (row_file, contract_file, history_file)) == 0
    )
    backlog = root / ".agent" / "collaboration" / "backlog.md"
    assert row.strip() in backlog.read_text(encoding="utf-8")
