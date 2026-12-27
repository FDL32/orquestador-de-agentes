"""Hermetic contract tests for WOT-2026-090a backlog prose extraction.

Before: each test creates only a small destination fixture under ``tmp_path``.
During: the atomic admission script, draft validator, backlog lint, and
consumer parser are exercised through their public module APIs.
After: no test mutates the real destination or requires network access.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml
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


_AMEND_ID = "WOT-2026-532"
_AMEND_OTHER = "WOT-2026-904b"
_AMEND_OLD = (
    "| Media | WOT-2026-532 | Titulo viejo | motor | pending | - | 2026-12-01 | - |"
)
_AMEND_NEW = (
    "| Media | WOT-2026-532 | Titulo nuevo | motor | pending | - | 2026-12-01 | - |"
)
_AMEND_SIGNATURE = "TR-000-1, 2026-12-24"


def _amend_backlog(eol: bytes, live: tuple[str, ...]) -> bytes:
    """Build the amendment backlog fixture."""
    lines = [
        HEADER.rstrip("\n").replace("\n", eol.decode()),
        "| Media | WOT-2026-904b | Otro | motor | pending | - | 2026-12-01 | - |",
        *live,
        "| Media | WOT-2026-904c | Otro | motor | pending | - | 2026-12-01 | - |",
        "",
        "## Otra seccion",
        "",
        _AMEND_OLD,
        "cola",
    ]
    return eol.join(line.encode() if isinstance(line, str) else line for line in lines)


def _amend_setup(
    root: Path,
    *,
    eol: bytes = b"\n",
    live: tuple[str, ...] = (_AMEND_OLD,),
    history: bytes | None = None,
    ficha: bytes | None = None,
) -> dict[str, Path]:
    """Create amendment destinations and payloads."""
    collab = root / ".agent" / "collaboration"
    collab.mkdir(parents=True)
    backlog = collab / "backlog.md"
    backlog.write_bytes(_amend_backlog(eol, live))
    history_path = collab / "ticket_history" / f"{_AMEND_ID}.md"
    if history is not None:
        history_path.parent.mkdir()
        history_path.write_bytes(history)
    ficha_path = collab / f"FICHA_{_AMEND_ID}.md"
    if ficha is not None:
        ficha_path.write_bytes(ficha)
    entrada = root / "entrada"
    entrada.mkdir()
    row = entrada / "row.md"
    row.write_bytes((_AMEND_NEW + "\n").encode())
    ficha_in = entrada / f"FICHA_{_AMEND_ID}.md"
    ficha_in.write_bytes(b"# FICHA WOT-2026-532\r\nlinea dos\n")
    return {
        "backlog": backlog,
        "ficha": ficha_path,
        "history": history_path,
        "row": row,
        "ficha_in": ficha_in,
    }


def _amend_run(root: Path, paths: dict[str, Path], **cambios: object) -> int:
    """Run the amendment CLI with optional argument changes."""
    sha = str(cambios.get("sha", hashlib.sha256(_AMEND_OLD.encode()).hexdigest()))
    firma = str(cambios.get("firma", _AMEND_SIGNATURE))
    args = [
        "--enmendar",
        "--project-root",
        str(root),
        "--ticket-id",
        _AMEND_ID,
        "--row-file",
        str(paths["row"]),
        "--ficha-file",
        str(paths["ficha_in"]),
        "--fila-antes-sha256",
        sha,
        "--firma",
        firma,
    ]
    args.extend(cambios.get("extra", []))
    return baa.main(args)


def _amend_snapshot(root: Path, paths: dict[str, Path]) -> tuple[bytes | None, ...]:
    """Capture amendment files and ticket-history directory presence."""
    return (
        *(
            path.read_bytes() if path.exists() else None
            for path in (paths["backlog"], paths["ficha"], paths["history"])
        ),
        paths["history"].parent.exists(),
    )


def _amend_block(eol: bytes) -> bytes:
    """Return the expected old-row history block."""
    return (
        f"## Fila de backlog.md antes de la enmienda ({_AMEND_SIGNATURE})".encode()
        + eol * 2
        + b"```"
        + eol
        + _AMEND_OLD.encode()
        + eol
        + b"```"
        + eol
    )


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
def test_090y_only_the_live_row_changes(tmp_path: Path, eol: bytes) -> None:
    """Only the selected live row changes."""
    paths = _amend_setup(tmp_path, eol=eol)
    assert _amend_run(tmp_path, paths) == 0
    assert paths["backlog"].read_bytes() == _amend_backlog(eol, (_AMEND_NEW,))


def test_090y_only_the_live_row_changes_when_it_is_the_last_line(
    tmp_path: Path,
) -> None:
    """A final unterminated live row keeps its missing newline."""
    paths = _amend_setup(tmp_path)
    paths["backlog"].write_bytes((HEADER + _AMEND_OLD).encode())
    assert _amend_run(tmp_path, paths) == 0
    assert paths["backlog"].read_bytes() == (HEADER + _AMEND_NEW).encode()


@pytest.mark.parametrize("ficha", [None, b"vieja\n"])
def test_090y_ficha_is_byte_identical_to_the_given_file(
    tmp_path: Path, ficha: bytes | None
) -> None:
    """The supplied ficha is copied byte-for-byte."""
    paths = _amend_setup(tmp_path, ficha=ficha)
    assert _amend_run(tmp_path, paths) == 0
    assert paths["ficha"].read_bytes() == paths["ficha_in"].read_bytes()


@pytest.mark.parametrize(
    ("history", "backlog_eol", "history_eol"),
    [
        (b"# H\nuno\n", b"\r\n", b"\n"),
        (b"# H\r\nuno\r\n", b"\n", b"\r\n"),
        (b"# H\r\nuno\r\ndos\n", b"\n", b"\r\n"),
        (b"# H\nuno\ndos\r\n", b"\r\n", b"\n"),
        (b"# H\r\nuno\n", b"\r\n", b"\n"),
    ],
)
def test_090y_history_grows_with_its_own_line_ending(
    tmp_path: Path, history: bytes, backlog_eol: bytes, history_eol: bytes
) -> None:
    """History chooses its own dominant line ending."""
    paths = _amend_setup(tmp_path, eol=backlog_eol, history=history)
    assert _amend_run(tmp_path, paths) == 0
    assert paths["history"].read_bytes() == history + history_eol + _amend_block(
        history_eol
    )


def test_090y_history_without_final_newline_keeps_its_prefix(tmp_path: Path) -> None:
    """History without a final newline receives two separators."""
    paths = _amend_setup(tmp_path, history=b"# H\nuno")
    assert _amend_run(tmp_path, paths) == 0
    assert paths["history"].read_bytes() == b"# H\nuno\n\n" + _amend_block(b"\n")


def test_090y_missing_history_is_created_in_lf(tmp_path: Path) -> None:
    """Missing history is created with LF regardless of backlog EOL."""
    paths = _amend_setup(tmp_path, eol=b"\r\n")
    assert _amend_run(tmp_path, paths) == 0
    assert paths[
        "history"
    ].read_bytes() == b"# Historial de WOT-2026-532\n\n" + _amend_block(b"\n")


def test_090y_changed_row_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A changed live row fails its stale fingerprint."""
    paths = _amend_setup(tmp_path, live=(_AMEND_OLD.replace("pending", "blocked"),))
    before = _amend_snapshot(tmp_path, paths)
    assert _amend_run(tmp_path, paths) == 1
    assert _amend_snapshot(tmp_path, paths) == before
    assert "fingerprint mismatch" in capsys.readouterr().err


@pytest.mark.parametrize("live", [(), (_AMEND_OLD, _AMEND_OLD)])
def test_090y_zero_or_two_live_rows_are_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], live: tuple[str, ...]
) -> None:
    """Zero or duplicate live rows fail closed."""
    paths = _amend_setup(tmp_path, live=live)
    before = _amend_snapshot(tmp_path, paths)
    assert _amend_run(tmp_path, paths) == 1
    assert _amend_snapshot(tmp_path, paths) == before
    assert f"found {len(live)}" in capsys.readouterr().err


def test_090y_repeating_the_order_does_not_duplicate_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Repeating an amendment is rejected as identical."""
    paths = _amend_setup(tmp_path)
    assert _amend_run(tmp_path, paths) == 0
    before = _amend_snapshot(tmp_path, paths)
    paths["row"].write_bytes((_AMEND_NEW + "\n").encode())
    assert (
        _amend_run(tmp_path, paths, sha=hashlib.sha256(_AMEND_NEW.encode()).hexdigest())
        == 1
    )
    assert _amend_snapshot(tmp_path, paths) == before
    assert "identical" in capsys.readouterr().err
    third_before = _amend_snapshot(tmp_path, paths)
    assert (
        _amend_run(tmp_path, paths, sha=hashlib.sha256(_AMEND_OLD.encode()).hexdigest())
        == 1
    )
    assert _amend_snapshot(tmp_path, paths) == third_before


@pytest.mark.parametrize(
    "content,needle",
    [
        ((_AMEND_NEW + "\n" + _AMEND_NEW + "\n").encode(), "exactly one markdown row"),
        (_AMEND_NEW.replace("| motor ", "").encode(), "eight columns"),
        (_AMEND_NEW.replace(_AMEND_ID, _AMEND_OTHER).encode(), "ticket cell"),
        (_AMEND_NEW.replace("Titulo nuevo", r"Titulo\|nuevo").encode(), "escaped pipe"),
        (
            _AMEND_NEW.replace("Titulo nuevo", r"Titulo\|nuevo")
            .replace("| motor ", "")
            .encode(),
            "escaped pipe",
        ),
    ],
)
def test_090y_malformed_new_row_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes, needle: str
) -> None:
    """Malformed amendment rows are rejected without writes."""
    paths = _amend_setup(tmp_path)
    paths["row"].write_bytes(content)
    before = _amend_snapshot(tmp_path, paths)
    assert _amend_run(tmp_path, paths) == 1
    assert _amend_snapshot(tmp_path, paths) == before
    assert needle in capsys.readouterr().err


@pytest.mark.parametrize(
    "kind,needle",
    [
        ("name", "ficha name"),
        ("mention", "does not mention"),
        ("bom", "BOM"),
        ("utf8", "utf-8"),
        ("empty", "signature"),
        ("spaces", "signature"),
        ("multiline", "signature"),
    ],
)
def test_090y_invalid_ficha_or_signature_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str, needle: str
) -> None:
    """Invalid ficha metadata or signatures are rejected."""
    paths = _amend_setup(tmp_path)
    if kind == "name":
        paths["ficha_in"].rename(paths["ficha_in"].with_name("OTRA.md"))
        paths["ficha_in"] = paths["ficha_in"].with_name("OTRA.md")
    elif kind == "mention":
        paths["ficha_in"].write_bytes(b"# FICHA sin identificador\n")
    elif kind == "bom":
        paths["ficha_in"].write_bytes(b"\xef\xbb\xbf# FICHA WOT-2026-532\n")
    elif kind == "utf8":
        paths["ficha_in"].write_bytes(b"# FICHA WOT-2026-532\n\xff")
    firma = {"empty": "", "spaces": "   ", "multiline": "TR-1\nTR-2"}.get(
        kind, _AMEND_SIGNATURE
    )
    before = _amend_snapshot(tmp_path, paths)
    assert _amend_run(tmp_path, paths, firma=firma) == 1
    assert _amend_snapshot(tmp_path, paths) == before
    assert needle in capsys.readouterr().err


@pytest.mark.parametrize("target", ["backlog", "ficha", "history"])
@pytest.mark.parametrize("state", ["ausentes", "carpeta_vacia", "presentes"])
def test_090y_failed_write_restores_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, state: str
) -> None:
    """A partial write restores files and directory presence."""
    ficha = b"vieja\r\n" if state == "presentes" else None
    history = b"# H\r\nuno\n" if state == "presentes" else None
    paths = _amend_setup(tmp_path, eol=b"\r\n", ficha=ficha, history=history)
    if state == "carpeta_vacia":
        paths["history"].parent.mkdir()
    before = _amend_snapshot(tmp_path, paths)
    calls: list[Path] = []
    real = baa._write_bytes

    def failing(path: Path, data: bytes) -> None:
        calls.append(path)
        if path == paths[target]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data[:7])
            raise OSError("synthetic write failure")
        real(path, data)

    monkeypatch.setattr(baa, "_write_bytes", failing)
    assert _amend_run(tmp_path, paths) == 1
    assert _amend_snapshot(tmp_path, paths) == before
    assert paths[target] in calls


def test_090y_interruption_restores_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KeyboardInterrupt during history write restores all destinations."""
    paths = _amend_setup(tmp_path, eol=b"\r\n")
    before = _amend_snapshot(tmp_path, paths)
    real = baa._write_bytes
    count = 0

    def interrupt(path: Path, data: bytes) -> None:
        nonlocal count
        count += 1
        if count == 3:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data[:7])
            raise KeyboardInterrupt
        real(path, data)

    monkeypatch.setattr(baa, "_write_bytes", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _amend_run(tmp_path, paths)
    assert _amend_snapshot(tmp_path, paths) == before


@pytest.mark.parametrize("missing", ["--contract-file", "--history-file"])
def test_090y_admission_still_requires_contract_and_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    """Admission mode still requires both legacy payloads."""
    root = _project(tmp_path)
    payloads = _payloads(root, "WOT-2026-905a")
    args = [
        "--project-root",
        str(root),
        "--ticket-id",
        "WOT-2026-905a",
        "--row-file",
        str(payloads[0]),
        "--contract-file",
        str(payloads[1]),
        "--history-file",
        str(payloads[2]),
    ]
    index = args.index(missing)
    del args[index : index + 2]
    destinations = _destinations(root, "WOT-2026-905a")
    before = {
        path: path.read_bytes() if path.exists() else None for path in destinations
    }
    with pytest.raises(SystemExit) as exc:
        baa.main(args)
    assert exc.value.code == 2 and missing in capsys.readouterr().err
    assert {
        path: path.read_bytes() if path.exists() else None for path in destinations
    } == before


@pytest.mark.parametrize(
    "extra", [["--contract-file", ""], ["--history-file", "exists"]]
)
def test_090y_mixing_modes_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    """Admission and amendment arguments cannot be mixed."""
    paths = _amend_setup(tmp_path)
    if extra[0] == "--history-file":
        paths["history"].parent.mkdir()
        paths["history"].write_bytes(b"exists\n")
    args = [
        "--enmendar",
        "--project-root",
        str(tmp_path),
        "--ticket-id",
        _AMEND_ID,
        "--row-file",
        str(paths["row"]),
        "--ficha-file",
        str(paths["ficha_in"]),
        "--fila-antes-sha256",
        hashlib.sha256(_AMEND_OLD.encode()).hexdigest(),
        "--firma",
        _AMEND_SIGNATURE,
        *extra,
    ]
    before = _amend_snapshot(tmp_path, paths)
    with pytest.raises(SystemExit) as exc:
        baa.main(args)
    assert exc.value.code == 2 and capsys.readouterr().err
    assert _amend_snapshot(tmp_path, paths) == before


@pytest.mark.parametrize(
    "extra", [["--ficha-file", "x"], ["--fila-antes-sha256", "x"], ["--firma", "x"]]
)
def test_090y_admission_rejects_amendment_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    """Admission mode rejects amendment-only arguments."""
    root = _project(tmp_path)
    payloads = _payloads(root, "WOT-2026-905b")
    args = [
        "--project-root",
        str(root),
        "--ticket-id",
        "WOT-2026-905b",
        "--row-file",
        str(payloads[0]),
        "--contract-file",
        str(payloads[1]),
        "--history-file",
        str(payloads[2]),
        *extra,
    ]
    destinations = _destinations(root, "WOT-2026-905b")
    before = {
        path: path.read_bytes() if path.exists() else None for path in destinations
    }
    with pytest.raises(SystemExit) as exc:
        baa.main(args)
    assert exc.value.code == 2 and extra[0] in capsys.readouterr().err
    assert {
        path: path.read_bytes() if path.exists() else None for path in destinations
    } == before


@pytest.mark.parametrize("missing", ["--ficha-file", "--fila-antes-sha256", "--firma"])
def test_090y_missing_amendment_argument_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    """Each amendment argument is required in amendment mode."""
    paths = _amend_setup(tmp_path)
    args = [
        "--enmendar",
        "--project-root",
        str(tmp_path),
        "--ticket-id",
        _AMEND_ID,
        "--row-file",
        str(paths["row"]),
        "--ficha-file",
        str(paths["ficha_in"]),
        "--fila-antes-sha256",
        hashlib.sha256(_AMEND_OLD.encode()).hexdigest(),
        "--firma",
        _AMEND_SIGNATURE,
    ]
    index = args.index(missing)
    del args[index : index + 2]
    before = _amend_snapshot(tmp_path, paths)
    with pytest.raises(SystemExit) as exc:
        baa.main(args)
    assert exc.value.code == 2 and missing in capsys.readouterr().err
    assert _amend_snapshot(tmp_path, paths) == before


def test_090y_producer_registry_still_cites_the_write() -> None:
    """The producer registry still points at the write seam."""
    root = Path(baa.__file__).resolve().parents[1]
    data = yaml.safe_load(
        (root / ".agent" / "config" / "producer_registry.yaml").read_text(
            encoding="utf-8"
        )
    )
    matches: list[dict[str, str]] = []

    def visit(value: object) -> None:
        if isinstance(value, dict):
            if str(value.get("script_linea", "")).startswith(
                "scripts/backlog_admit_atomic.py:"
            ):
                matches.append(value)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(data)
    assert len(matches) == 1
    line = (
        Path(baa.__file__)
        .read_text()
        .splitlines()[int(matches[0]["script_linea"].rsplit(":", 1)[1]) - 1]
    )
    assert matches[0]["script_contiene"] in line


_ARCH_ID = "WOT-2026-590"
_ARCH_B = "WOT-2026-590a"
_ARCH_C = "WOT-2026-590c"
_ARCH_UUID = "123e4567-e89b-12d3-a456-426614174000"
_ARCH_SIGN = "CO-000, 2026-12-27"
_ARCH_ROW = (
    "| Media | WOT-2026-590 | Titulo viejo | motor | pending | - | 2099-01-01 | - |"
)
_ARCH_DONE = (
    "# Historico\n\n"
    "| Ticket | Estado | Nota |\n"
    "|--------|--------|------|\n"
    "| WOT-2026-901a | completed | antiguo |\n\n"
    "## Cierres\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|-----------|--------|--------|-------|--------|------------|--------|--------------|\n"
    "| Media | WOT-2026-901b | Cerrado | motor | completed | - | 2099-01-01 | - |\n"
)


def _arch_setup(
    root: Path,
    *,
    eol: bytes = b"\n",
    done_eol: bytes = b"\n",
    live: tuple[str, ...] = (_ARCH_ROW,),
    others: tuple[str, ...] = (),
    done: str = _ARCH_DONE,
    history: bytes | None = None,
) -> dict[str, Path]:
    """Create the isolated archive destinations.

    Before: ``root`` is an empty temporary directory and all rows are valid.
    During: backlog, archive, optional history, and a text input are written.
    After: returned paths identify every destination used by the archive CLI.
    """
    collab = root / ".agent" / "collaboration"
    backlog = collab / "backlog.md"
    done_path = collab / "_archive" / "backlog_done.md"
    history_path = collab / "ticket_history" / f"{_ARCH_ID}.md"
    backlog.parent.mkdir(parents=True)
    done_path.parent.mkdir(parents=True)
    rows = (
        "| Media | WOT-2026-901c | Antes | motor | pending | - | 2099-01-01 | - |",
        *live,
        *others,
    )
    backlog_body = HEADER + "\n".join(rows) + "\n\n## Otra seccion\ncola\n"
    backlog.write_bytes(backlog_body.replace("\n", eol.decode()).encode())
    done_path.write_bytes(done.replace("\n", done_eol.decode()).encode())
    if history is not None:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_bytes(history)
    entrada = root / "entrada"
    entrada.mkdir()
    text_file = entrada / "texto.md"
    text_file.write_bytes(b"Sustituida por WOT-2026-901b\n")
    return {
        "backlog": backlog,
        "done": done_path,
        "history": history_path,
        "text": text_file,
    }


def _arch_repo(root: Path) -> dict[str, str]:
    """Build a temporary delivery repository with ticket-shaped commits.

    Before: ``root`` is an isolated temporary directory with no repository.
    During: empty commits are made with explicit per-process identities only.
    After: commit names map to their full reachable SHA-1 values.
    """
    repo = root / "entrega"
    repo.mkdir()
    clean_env = {
        key: value
        for key, value in __import__("os").environ.items()
        if not key.startswith("GIT_")
    }

    def run(*args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            env=clean_env,
        )
        return result.stdout.decode().strip()

    run("init", "-q")
    common = (
        "-c",
        "user.name=Archive Test",
        "-c",
        "user.email=archive@example.invalid",
        "-c",
        "commit.gpgsign=false",
    )

    def commit(message: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *common, "commit", "--allow-empty", "-m", message],
            check=True,
            capture_output=True,
            env=clean_env,
        ).stdout.decode(errors="replace") and run("rev-parse", "HEAD")

    return {
        "asunto": commit(f"{_ARCH_ID}: hecho"),
        "trailer": commit("Otra cosa\n\nTicket: WOT-2026-590"),
        "b": commit(f"{_ARCH_B}: hecho"),
        "sin": commit("Sin ticket"),
        "cuerpo": commit("Nota\n\nTicket: WOT-2026-590\n\nProsa posterior"),
        "head": run("rev-parse", "HEAD"),
    }


def _arch_sha(row: str = _ARCH_ROW) -> str:
    """Return the fingerprint expected by the archive precondition.

    Before: ``row`` is the literal live row without a line ending.
    During: its UTF-8 bytes are hashed with SHA-256.
    After: the hexadecimal digest can be passed as ``--fila-antes-sha256``.
    """
    return hashlib.sha256(row.encode()).hexdigest()


def _arch_done_args(root: Path, sha: str, **cambios: object) -> list[str]:
    """Build completed archive CLI arguments with controlled overrides.

    Before: archive fixtures and a valid commit exist under ``root``.
    During: the common completed-mode arguments are assembled without I/O.
    After: the returned list is ready for ``baa.main``.
    """
    args = [
        "--archivar",
        "--completada",
        "--project-root",
        str(root),
        "--ticket-id",
        _ARCH_ID,
        "--fila-antes-sha256",
        str(cambios.get("huella", _arch_sha())),
        "--firma",
        str(cambios.get("firma", _ARCH_SIGN)),
        "--sha",
        sha,
        "--repo-entrega",
        str(Path(root) / "entrega"),
    ]
    args.extend(cambios.get("extra", []))
    return args


def _arch_super_args(root: Path, **cambios: object) -> list[str]:
    """Build substituted archive CLI arguments and its replacement text.

    Before: ``root`` has an archive fixture and the fixed UUID is available.
    During: the text input and substituted-mode arguments are assembled.
    After: the returned list is ready for ``baa.main``.
    """
    paths = cambios.get("paths")
    text_path = (
        paths["text"] if isinstance(paths, dict) else root / "entrada" / "texto.md"
    )
    args = [
        "--archivar",
        "--sustituida",
        "--project-root",
        str(root),
        "--ticket-id",
        _ARCH_ID,
        "--fila-antes-sha256",
        str(cambios.get("huella", _arch_sha())),
        "--firma",
        str(cambios.get("firma", _ARCH_SIGN)),
        "--texto-file",
        str(text_path),
        "--message-id",
        _ARCH_UUID,
    ]
    args.extend(cambios.get("extra", []))
    return args


def _arch_snapshot(root: Path, paths: dict[str, Path]) -> tuple[bytes | None, ...]:
    """Capture archive files and ticket-history directory presence.

    Before: ``paths`` identifies the three archive destinations.
    During: each file is read if present and the history directory is checked.
    After: the tuple is suitable for byte-exact rollback assertions.
    """
    return (
        *(
            path.read_bytes() if path.exists() else None
            for path in (paths["backlog"], paths["done"], paths["history"])
        ),
        paths["history"].parent.exists(),
    )


def _arch_block(row: str, eol: bytes, firma: str = _ARCH_SIGN) -> bytes:
    """Return the expected archive history block.

    Before: ``row`` is the exact live row and ``eol`` is the history ending.
    During: the archive heading and fenced literal row are composed.
    After: bytes match the block that archive must append.
    """
    return (
        f"## Fila de backlog.md antes de archivar ({firma})".encode()
        + eol * 2
        + b"```"
        + eol
        + row.encode()
        + eol
        + b"```"
        + eol
    )


def _arch_completed_row(row: str, sha: str) -> str:
    """Replace only status and terminal provenance cells in a live row.

    Before: ``row`` has eight pipe-delimited cells.
    During: status and final cell are replaced in a parsed cell list.
    After: all other cell bytes and their spacing are preserved.
    """
    cells = row.split("|")
    cells[5] = " completed "
    cells[8] = f" commit:{sha} "
    return "|".join(cells)


def _arch_substituted_row(row: str) -> str:
    """Replace the substituted row's title, state, and provenance cells.

    Before: ``row`` is the unchanged eight-column live row.
    During: the title gets the fixed replacement notice and terminal marker.
    After: a literal expected archived row is returned.
    """
    cells = row.split("|")
    cells[3] = " [Sustituida por WOT-2026-901b] Titulo viejo "
    cells[5] = " superseded "
    cells[8] = f" external:usuario-{_ARCH_UUID} "
    return "|".join(cells)


def _arch_dependency_row(ticket_id: str, depends: str, title: str = "Otro") -> str:
    """Create a dependency-focused eight-column live row.

    Before: ``ticket_id`` and ``depends`` are plain table values.
    During: a standard pending row is formatted with the requested dependency.
    After: the row can be inserted into an archive fixture.
    """
    return f"| Media | {ticket_id} | {title} | motor | pending | {depends} | 2099-01-01 | - |"


def _arch_ids(*contents: bytes) -> set[str]:
    """Extract ticket cells from markdown table rows.

    Before: ``contents`` are the pre- or post-operation backlog and archive bytes.
    During: table rows are split without interpreting prose mentions as ids.
    After: the set represents the ticket-cell population for conservation checks.
    """
    result: set[str] = set()
    for content in contents:
        for line in content.decode().splitlines():
            if not line.startswith("|"):
                continue
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) >= 2:
                result.add(cells[1])
    return result


def test_090z_a01_completed_moves_the_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-01 completed moves the live row and updates dependencies."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    before_backlog = paths["backlog"].read_bytes()
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    expected_backlog = before_backlog.replace((_ARCH_ROW + "\n").encode(), b"", 1)
    expected_done = (
        _ARCH_DONE.encode()
        + (_arch_completed_row(_ARCH_ROW, repo["asunto"]) + "\n").encode()
    )
    assert paths["backlog"].read_bytes() == expected_backlog
    assert paths["done"].read_bytes() == expected_done
    assert paths[
        "history"
    ].read_bytes() == b"# Historial de WOT-2026-590\n\n" + _arch_block(_ARCH_ROW, b"\n")
    output = capsys.readouterr().out
    assert "archived WOT-2026-590" in output
    assert "dependencies updated: none" in output


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_090z_a01_last_line_keeps_the_previous_newline(
    tmp_path: Path, eol: bytes
) -> None:
    """a-01 last-line removal preserves the prior line ending."""
    paths = _arch_setup(tmp_path, eol=eol)
    previous = (
        "| Media | WOT-2026-901c | Antes | motor | pending | - | 2099-01-01 | - |"
    )
    paths["backlog"].write_bytes(
        (HEADER + previous + "\n" + _ARCH_ROW).replace("\n", eol.decode()).encode()
    )
    repo = _arch_repo(tmp_path)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    expected_backlog = (HEADER + previous + "\n").replace("\n", eol.decode()).encode()
    assert paths["backlog"].read_bytes() == expected_backlog
    assert (
        paths["done"].read_bytes()
        == _ARCH_DONE.encode()
        + (_arch_completed_row(_ARCH_ROW, repo["asunto"]) + "\n").encode()
    )


def test_090z_a02_superseded_moves_the_row_with_its_text(tmp_path: Path) -> None:
    """a-02 superseded moves the row with the replacement text."""
    paths = _arch_setup(tmp_path)
    assert baa.main(_arch_super_args(tmp_path)) == 0
    assert (
        paths["done"].read_bytes()
        == _ARCH_DONE.encode() + (_arch_substituted_row(_ARCH_ROW) + "\n").encode()
    )


@pytest.mark.parametrize(
    "final", ["completada", "sustituida"], ids=["completada", "sustituida"]
)
def test_090z_a03_row_is_not_lost(tmp_path: Path, final: str) -> None:
    """a-03 preserves the row id in archive and history exactly once."""
    paths = _arch_setup(tmp_path)
    before_ids = _arch_ids(paths["backlog"].read_bytes(), paths["done"].read_bytes())
    if final == "completada":
        repo = _arch_repo(tmp_path)
        assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    else:
        assert baa.main(_arch_super_args(tmp_path)) == 0
    after_backlog = paths["backlog"].read_bytes()
    after_done = paths["done"].read_bytes()
    assert _arch_ids(after_backlog, after_done) == before_ids
    assert _ARCH_ROW.encode() not in after_backlog
    assert (
        after_done
        == _ARCH_DONE.encode()
        + (
            (
                _arch_completed_row(_ARCH_ROW, repo["asunto"])
                if final == "completada"
                else _arch_substituted_row(_ARCH_ROW)
            )
            + "\n"
        ).encode()
    )
    assert paths["history"].read_bytes() == (
        b"# Historial de WOT-2026-590\n\n" + _arch_block(_ARCH_ROW, b"\n")
    )


def test_090z_a04_only_that_dependency_is_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-04 removes only exact dependency elements and reports changed rows."""
    live = (
        _arch_dependency_row("WOT-2026-902a", f"{_ARCH_ID}, {_ARCH_B}"),
        _arch_dependency_row("WOT-2026-902b", f"{_ARCH_B}; {_ARCH_ID}"),
        _arch_dependency_row("WOT-2026-902c", f"{_ARCH_B}; {_ARCH_ID}, {_ARCH_C}"),
        _arch_dependency_row("WOT-2026-902d", _ARCH_ID),
        _arch_dependency_row("WOT-2026-902e", _ARCH_B),
    )
    paths = _arch_setup(tmp_path, live=(_ARCH_ROW,), others=live)
    before = paths["backlog"].read_bytes()
    repo = _arch_repo(tmp_path)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    expected = before.replace((_ARCH_ROW + "\n").encode(), b"")
    replacements = (
        (live[0], _arch_dependency_row("WOT-2026-902a", _ARCH_B)),
        (live[1], _arch_dependency_row("WOT-2026-902b", _ARCH_B)),
        (
            live[2],
            _arch_dependency_row("WOT-2026-902c", f"{_ARCH_B}, {_ARCH_C}"),
        ),
        (live[3], _arch_dependency_row("WOT-2026-902d", "-")),
    )
    for old, new in replacements:
        expected = expected.replace((old + "\n").encode(), (new + "\n").encode())
    assert paths["backlog"].read_bytes() == expected
    output = capsys.readouterr().out.splitlines()
    assert output[-1] == (
        "[backlog-admit] dependencies updated: WOT-2026-902a, "
        "WOT-2026-902b, WOT-2026-902c, WOT-2026-902d"
    )


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_090z_a04_other_columns_are_untouched(tmp_path: Path, eol: bytes) -> None:
    """a-04 other columns remain byte-identical while one dependency cell changes."""
    cited = _arch_dependency_row(
        "WOT-2026-902a", "-", f"Cita a {_ARCH_ID}, y a {_ARCH_B}"
    )
    changed = _arch_dependency_row(
        "WOT-2026-902b",
        f"{_ARCH_ID}, {_ARCH_B}; {_ARCH_C}",
        f"Cita a {_ARCH_ID}, y a {_ARCH_B}",
    )
    paths = _arch_setup(tmp_path, eol=eol, others=(cited, changed))
    before = paths["backlog"].read_bytes()
    repo = _arch_repo(tmp_path)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    after = paths["backlog"].read_bytes()
    expected = before.replace(_ARCH_ROW.encode() + eol, b"").replace(
        changed.encode(),
        changed.replace(
            f"| {_ARCH_ID}, {_ARCH_B}; {_ARCH_C} |", f"| {_ARCH_B}; {_ARCH_C} |"
        ).encode(),
    )
    assert after == expected


def test_090z_a04b_citation_with_other_text_stops(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-04b rejects prose citations and preserves all three destinations."""
    rows = (
        _arch_dependency_row("WOT-2026-902a", f"serializar con {_ARCH_ID}"),
        _arch_dependency_row("WOT-2026-902b", f"{_ARCH_ID} (nota)"),
        _arch_dependency_row("WOT-2026-902c", _ARCH_ID),
    )
    paths = _arch_setup(tmp_path, others=rows)
    repo = _arch_repo(tmp_path)
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    error = capsys.readouterr().err
    assert "902a" in error and "902b" in error
    assert "902c" not in error
    assert "--enmendar" in error


def test_090z_a04b_longer_id_with_text_is_not_a_citation(tmp_path: Path) -> None:
    """a-04b longer ticket ids are not citations of the shorter id."""
    row = _arch_dependency_row("WOT-2026-902a", f"serializar con {_ARCH_B}")
    paths = _arch_setup(tmp_path, others=(row,))
    repo = _arch_repo(tmp_path)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    assert row.encode() in paths["backlog"].read_bytes()


def test_090z_a04b_quote_line_is_not_a_row(tmp_path: Path) -> None:
    """a-04b ignores a quoted prose line even when it contains the ticket id."""
    quote = "> Nota: serializar con WOT-2026-590"
    dependent = _arch_dependency_row("WOT-2026-902a", _ARCH_ID)
    paths = _arch_setup(tmp_path, others=(quote, dependent))
    before = paths["backlog"].read_bytes()
    repo = _arch_repo(tmp_path)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    expected = before.replace((_ARCH_ROW + "\n").encode(), b"").replace(
        dependent.encode(), _arch_dependency_row("WOT-2026-902a", "-").encode()
    )
    assert paths["backlog"].read_bytes() == expected


def test_090z_a04b_same_citations_as_the_validator() -> None:
    """a-04b shares exact citation boundaries with the backlog validator."""
    previous = getattr(cbc, "_BOUND_ALTERNATION", None)
    cbc.bind_ticket_prefix("WOT|WP|WT")
    values: set[bool] = set()
    try:
        texts = [
            _ARCH_ID,
            f"({_ARCH_ID})",
            f"[{_ARCH_ID}]",
            f"x-{_ARCH_ID}",
            _ARCH_B,
            f"{_ARCH_ID}-b",
            f"_{_ARCH_ID}",
            f"{_ARCH_ID}.",
        ]
        for text in texts:
            assert baa._mentions_ticket(text, _ARCH_ID) == (
                _ARCH_ID in cbc._DEPENDS_ON_ID_RE.findall(text)
            )
            values.add(baa._mentions_ticket(text, _ARCH_ID))
    finally:
        if previous:
            cbc.bind_ticket_prefix(previous)
        else:
            cbc.unbind_ticket_patterns()
    assert values == {True, False}


def test_090z_a05_changed_row_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-05 rejects a stale live-row fingerprint without writes."""
    paths = _arch_setup(
        tmp_path, live=(_ARCH_ROW.replace("Titulo viejo", "Titulo nuevo"),)
    )
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_super_args(tmp_path)) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert "fingerprint mismatch" in capsys.readouterr().err


@pytest.mark.parametrize("live", [(), (_ARCH_ROW, _ARCH_ROW)], ids=["cero", "dos"])
def test_090z_a06_zero_or_two_rows_are_rejected(
    tmp_path: Path, live: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    """a-06 rejects zero or duplicate live rows without writes."""
    paths = _arch_setup(tmp_path, live=live)
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_super_args(tmp_path)) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert f"found {len(live)}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "done_variant",
    ["primera_celda", "segunda_celda"],
    ids=["primera_celda", "segunda_celda"],
)
def test_090z_a07_already_archived_is_rejected(
    tmp_path: Path, done_variant: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-07 rejects an exact id already present in either archive table."""
    done = (
        _ARCH_DONE.replace("WOT-2026-901a", _ARCH_ID)
        if done_variant == "primera_celda"
        else _ARCH_DONE.replace("WOT-2026-901b", _ARCH_ID)
    )
    paths = _arch_setup(tmp_path, done=done)
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_super_args(tmp_path)) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert "already archived" in capsys.readouterr().err


def test_090z_a07_mention_in_an_archived_title_is_not_archived(tmp_path: Path) -> None:
    """a-07 ignores an id mentioned only in an archived title."""
    done = _ARCH_DONE.replace("Cerrado", f"Cerrado {_ARCH_ID}")
    _arch_setup(tmp_path, done=done)
    assert baa.main(_arch_super_args(tmp_path)) == 0


def test_090z_a07_not_pending_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-07 rejects a live row whose state is not pending."""
    blocked = _ARCH_ROW.replace("pending", "blocked")
    paths = _arch_setup(tmp_path, live=(blocked,))
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_super_args(tmp_path, huella=_arch_sha(blocked))) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert "pending" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("history_eol", "firma"),
    [(b"\n", _ARCH_SIGN), (b"\r\n", "OTRA, 2026-12-27")],
    ids=["lf", "crlf_otra_firma"],
)
def test_090z_a07_history_with_the_block_is_rejected(
    tmp_path: Path,
    history_eol: bytes,
    firma: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """a-07 rejects an existing archive block for the same literal row."""
    block = _arch_block(_ARCH_ROW, history_eol, firma)
    paths = _arch_setup(
        tmp_path, history=b"# Historial de WOT-2026-590" + history_eol * 2 + block
    )
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_super_args(tmp_path)) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert "history" in capsys.readouterr().err.lower()


def test_090z_a07_amendment_block_with_the_same_row_is_accepted(tmp_path: Path) -> None:
    """a-07 accepts an amendment block containing the same literal row."""
    amendment = (
        b"## Fila de backlog.md antes de la enmienda (OTRA, 2026-12-27)\n\n```\n"
        + _ARCH_ROW.encode()
        + b"\n```\n"
    )
    paths = _arch_setup(
        tmp_path, history=b"# Historial de WOT-2026-590\n\n" + amendment
    )
    before = paths["history"].read_bytes()
    assert baa.main(_arch_super_args(tmp_path)) == 0
    assert paths["history"].read_bytes() == before + b"\n" + _arch_block(
        _ARCH_ROW, b"\n"
    )


@pytest.mark.parametrize(
    "kind",
    ["otro_ticket", "inexistente", "sin_ticket", "en_el_cuerpo", "corto"],
    ids=["otro_ticket", "inexistente", "sin_ticket", "en_el_cuerpo", "corto"],
)
def test_090z_a08_wrong_commit_is_rejected(
    tmp_path: Path, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-08 rejects commits whose subject, trailer, or reachability is invalid."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    if kind == "otro_ticket":
        _arch_setup(tmp_path / "control")
        valid_repo = _arch_repo(tmp_path / "control")
        assert (
            baa.main(_arch_done_args(tmp_path / "control", valid_repo["asunto"])) == 0
        )
    sha = {
        "otro_ticket": repo["b"],
        "inexistente": "0" * 40,
        "sin_ticket": repo["sin"],
        "en_el_cuerpo": repo["cuerpo"],
        "corto": repo["asunto"][:12],
    }[kind]
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_done_args(tmp_path, sha)) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    error = capsys.readouterr().err
    needle = {
        "otro_ticket": "another ticket",
        "inexistente": "not a commit",
        "sin_ticket": "another ticket",
        "en_el_cuerpo": "another ticket",
        "corto": "40 hex",
    }[kind]
    assert needle in error


def _arch_drop(args: list[str], option: str) -> list[str]:
    """Remove one option and its value from a prepared archive command."""
    result = list(args)
    index = result.index(option)
    width = 1 if option in {"--completada", "--sustituida"} else 2
    del result[index : index + width]
    return result


def _arch_invalid_args(
    case: str,
    args: list[str],
    text: Path,
    tmp_path: Path,
    paths: dict[str, Path],
    repo: dict[str, str],
) -> list[str]:
    """Apply exactly one invalid-input mutation to a valid archive command."""

    def replace_value(value: str) -> list[str]:
        result = list(args)
        result[result.index(_ARCH_UUID)] = value
        return result

    def replace_signature(value: str) -> list[str]:
        result = list(args)
        result[result.index(_ARCH_SIGN)] = value
        return result

    def write_text(content: bytes) -> list[str]:
        text.write_bytes(content)
        return args

    def append_option(option: str, value: str | None = None) -> list[str]:
        return args + [option] + ([] if value is None else [value])

    def done_without(option: str) -> list[str]:
        return _arch_drop(_arch_done_args(tmp_path, repo["asunto"]), option)

    handlers = {
        "uuid_malo": lambda: replace_value("not-a-uuid"),
        "uuid_sin_guiones": lambda: replace_value(_ARCH_UUID.replace("-", "")),
        "texto_dos_lineas": lambda: write_text(b"una\ndos\n"),
        "texto_vacio": lambda: write_text(b"\n"),
        "texto_con_barra": lambda: write_text(b"una | dos\n"),
        "dos_finales": lambda: append_option("--completada"),
        "ninguno": lambda: _arch_drop(args, "--sustituida"),
        "con_enmendar": lambda: append_option("--enmendar"),
        "con_row_file": lambda: append_option("--row-file", str(tmp_path / "row.md")),
        "con_contract_file": lambda: append_option(
            "--contract-file", str(tmp_path / "contract.md")
        ),
        "con_history_file": lambda: append_option(
            "--history-file", str(tmp_path / "history.md")
        ),
        "con_ficha_file": lambda: append_option(
            "--ficha-file", str(tmp_path / "ficha.md")
        ),
        "sha_en_sustituida": lambda: append_option("--sha", "0" * 40),
        "texto_en_completada": lambda: _arch_done_args(
            tmp_path,
            repo["asunto"],
            extra=["--texto-file", str(text)],
        ),
        "falta_sha": lambda: done_without("--sha"),
        "falta_repo": lambda: done_without("--repo-entrega"),
        "falta_message_id": lambda: _arch_drop(args, "--message-id"),
        "falta_huella": lambda: _arch_drop(args, "--fila-antes-sha256"),
        "falta_firma": lambda: _arch_drop(args, "--firma"),
        "firma_vacia": lambda: replace_signature(""),
        "firma_dos_lineas": lambda: replace_signature("una\ndos"),
    }
    return handlers[case]()


def test_090z_a09_unreachable_commit_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-09 rejects an otherwise valid commit until HEAD reaches it."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    repo_path = tmp_path / "entrega"
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        {
            "GIT_AUTHOR_NAME": "Archive Test",
            "GIT_AUTHOR_EMAIL": "archive@example.invalid",
            "GIT_COMMITTER_NAME": "Archive Test",
            "GIT_COMMITTER_EMAIL": "archive@example.invalid",
        }
    )
    tree = (
        subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", f"{repo['head']}^{{tree}}"],
            check=True,
            capture_output=True,
            env=env,
        )
        .stdout.strip()
        .decode()
    )
    isolated = (
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "commit-tree",
                tree,
                "-m",
                f"{_ARCH_ID}: aislado",
            ],
            check=True,
            capture_output=True,
            env=env,
        )
        .stdout.decode()
        .strip()
    )
    args = _arch_done_args(tmp_path, isolated)
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(args) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert "not reachable" in capsys.readouterr().err
    subprocess.run(
        ["git", "-C", str(repo_path), "update-ref", "HEAD", isolated],
        check=True,
        capture_output=True,
        env=env,
    )
    assert baa.main(args) == 0
    assert f"commit:{isolated}".encode() in paths["done"].read_bytes()


@pytest.mark.parametrize("kind", ["asunto", "trailer"], ids=["asunto", "trailer"])
def test_090z_a10_subject_or_trailer_is_enough(tmp_path: Path, kind: str) -> None:
    """a-10 accepts either the ticket subject or its exact trailer."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    assert baa.main(_arch_done_args(tmp_path, repo[kind])) == 0
    expected = (
        _ARCH_DONE.encode()
        + _arch_completed_row(_ARCH_ROW, repo[kind]).encode()
        + b"\n"
    )
    assert paths["done"].read_bytes() == expected


def test_090z_a10_non_utf8_locale_subject_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a-10 accepts a ticket subject containing a locale-only byte."""
    paths = _arch_setup(tmp_path)
    _arch_repo(tmp_path)
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        {
            "GIT_AUTHOR_NAME": "Archive Test",
            "GIT_AUTHOR_EMAIL": "archive@example.invalid",
            "GIT_COMMITTER_NAME": "Archive Test",
            "GIT_COMMITTER_EMAIL": "archive@example.invalid",
        }
    )
    message = tmp_path / "mensaje"
    message.write_bytes("WOT-2026-590: \u00cdndice\n".encode())
    commit = (
        subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path / "entrega"),
                "commit-tree",
                "HEAD^{tree}",
                "-p",
                "HEAD",
                "-F",
                str(message),
            ],
            check=True,
            capture_output=True,
            env=env,
        )
        .stdout.decode()
        .strip()
    )
    subprocess.run(
        ["git", "-C", str(tmp_path / "entrega"), "update-ref", "HEAD", commit],
        check=True,
        capture_output=True,
        env=env,
    )
    real_run = subprocess.run

    def locale_run(*args: object, **kwargs: object) -> object:
        if (
            kwargs.get("text") or kwargs.get("universal_newlines")
        ) and "encoding" not in kwargs:
            kwargs["encoding"] = "cp1252"
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", locale_run)
    assert baa.main(_arch_done_args(tmp_path, commit)) == 0
    expected = (
        _ARCH_DONE.encode() + _arch_completed_row(_ARCH_ROW, commit).encode() + b"\n"
    )
    assert paths["done"].read_bytes() == expected


@pytest.mark.parametrize(
    ("case", "needle"),
    [
        ("uuid_malo", "--message-id"),
        ("uuid_sin_guiones", "--message-id"),
        ("texto_dos_lineas", "--texto-file"),
        ("texto_vacio", "--texto-file"),
        ("texto_con_barra", "--texto-file"),
        ("dos_finales", "exactly one"),
        ("ninguno", "exactly one"),
        ("con_enmendar", "--enmendar"),
        ("con_row_file", "--row-file"),
        ("con_contract_file", "--contract-file"),
        ("con_history_file", "--history-file"),
        ("con_ficha_file", "--ficha-file"),
        ("sha_en_sustituida", "--sha"),
        ("texto_en_completada", "--texto-file"),
        ("falta_sha", "--sha"),
        ("falta_repo", "--repo-entrega"),
        ("falta_message_id", "--message-id"),
        ("falta_huella", "--fila-antes-sha256"),
        ("falta_firma", "--firma"),
        ("firma_vacia", "signature"),
        ("firma_dos_lineas", "signature"),
    ],
    ids=lambda value: value,
)
def test_090z_a11_invalid_input_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str, needle: str
) -> None:
    """a-11 rejects one malformed archive argument without writing."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    text = paths["text"]
    text.write_bytes(b"Sustituida por WOT-2026-901b\n")
    args = _arch_super_args(tmp_path)
    args = _arch_invalid_args(case, args, text, tmp_path, paths, repo)
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(args) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert needle in capsys.readouterr().err


def test_090z_a11_seven_columns_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-11 rejects a live row with seven columns and a matching fingerprint."""
    bad = _ARCH_ROW.replace(" | - |", " |", 1)
    paths = _arch_setup(tmp_path, live=(bad,))
    repo = _arch_repo(tmp_path)
    before = _arch_snapshot(tmp_path, paths)
    assert (
        baa.main(_arch_done_args(tmp_path, repo["asunto"], huella=_arch_sha(bad))) == 1
    )
    assert _arch_snapshot(tmp_path, paths) == before
    assert "eight columns" in capsys.readouterr().err


@pytest.mark.parametrize(
    "row_kind", ["viva", "dependiente"], ids=["viva", "dependiente"]
)
def test_090z_a11_row_without_final_pipe_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], row_kind: str
) -> None:
    """a-11 rejects rows with prose after the last pipe."""
    if row_kind == "viva":
        row = _ARCH_ROW + " nota"
        needle = "eight columns"
        paths = _arch_setup(tmp_path, live=(row,))
        args = _arch_super_args(tmp_path, huella=_arch_sha(row))
    else:
        row = _arch_dependency_row("WOT-2026-902a", _ARCH_ID) + " nota"
        needle = "--enmendar"
        paths = _arch_setup(tmp_path, others=(row,))
        args = _arch_super_args(tmp_path)
    _arch_repo(tmp_path)
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(args) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert needle in capsys.readouterr().err


@pytest.mark.parametrize(
    ("target", "eol", "bad"),
    [
        ("backlog", b"\n", b"\r\n"),
        ("backlog", b"\r\n", b"\n"),
        ("done", b"\n", b"\r\n"),
        ("done", b"\r\n", b"\n"),
    ],
    ids=["backlog_un_crlf", "backlog_un_lf", "done_un_crlf", "done_un_lf"],
)
def test_090z_a11_mixed_line_endings_are_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    target: str,
    eol: bytes,
    bad: bytes,
) -> None:
    """a-11 rejects mixed line endings in either archive destination."""
    paths = _arch_setup(tmp_path, eol=eol, done_eol=eol)
    content = paths[target].read_bytes()
    source = b"\r\n" if eol == b"\r\n" else b"\n"
    paths[target].write_bytes(content.replace(source, bad, 1))
    repo = _arch_repo(tmp_path)
    before = _arch_snapshot(tmp_path, paths)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert str(paths[target]) in capsys.readouterr().err


@pytest.mark.parametrize(
    "argument",
    [
        "--completada",
        "--sustituida",
        "--sha",
        "--repo-entrega",
        "--texto-file",
        "--message-id",
    ],
    ids=["completada", "sustituida", "sha", "repo-entrega", "texto-file", "message-id"],
)
def test_090z_a11_archive_arguments_need_the_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argument: str
) -> None:
    """a-11 requires --archivar before every archive-only argument."""
    root = _project(tmp_path)
    payloads = _payloads(root, "WOT-2026-905c")
    values = {
        "--completada": [],
        "--sustituida": [],
        "--sha": ["0" * 40],
        "--repo-entrega": [str(tmp_path / "repo")],
        "--texto-file": [str(tmp_path / "texto")],
        "--message-id": [_ARCH_UUID],
    }
    args = ["--project-root", str(root), "--ticket-id", "WOT-2026-905c"]
    args.extend(
        [
            "--row-file",
            str(payloads[0]),
            "--contract-file",
            str(payloads[1]),
            "--history-file",
            str(payloads[2]),
        ]
    )
    args.extend([argument, *values[argument]])
    with pytest.raises(SystemExit) as exc:
        baa.main(args)
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert argument in error and "--archivar" in error


@pytest.mark.parametrize("mode", ["alta", "enmienda"], ids=["alta", "enmienda"])
def test_090z_a11_row_file_is_still_required(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    """a-11 keeps --row-file mandatory for admission and amendment."""
    if mode == "alta":
        root = _project(tmp_path)
        payloads = _payloads(root, "WOT-2026-905d")
        args = [
            "--project-root",
            str(root),
            "--ticket-id",
            "WOT-2026-905d",
            "--contract-file",
            str(payloads[1]),
            "--history-file",
            str(payloads[2]),
        ]
        destination_paths = _destinations(root, "WOT-2026-905d")
        before = tuple(
            path.read_bytes() if path.exists() else None for path in destination_paths
        )
    else:
        paths = _amend_setup(tmp_path)
        args = [
            "--enmendar",
            "--project-root",
            str(tmp_path),
            "--ticket-id",
            _AMEND_ID,
            "--ficha-file",
            str(paths["ficha_in"]),
            "--fila-antes-sha256",
            hashlib.sha256(_AMEND_OLD.encode()).hexdigest(),
            "--firma",
            _AMEND_SIGNATURE,
        ]
        before = _amend_snapshot(tmp_path, paths)
    with pytest.raises(SystemExit) as exc:
        baa.main(args)
    assert exc.value.code == 2
    assert "--row-file" in capsys.readouterr().err
    if mode == "alta":
        assert (
            tuple(
                path.read_bytes() if path.exists() else None
                for path in destination_paths
            )
            == before
        )
    else:
        assert _amend_snapshot(tmp_path, paths) == before


@pytest.mark.parametrize("failure_at", [1, 2, 3], ids=["1", "2", "3"])
@pytest.mark.parametrize(
    "history_state",
    ["sin_historial", "con_historial"],
    ids=["sin_historial", "con_historial"],
)
def test_090z_a12_failed_write_restores_everything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_at: int,
    history_state: str,
) -> None:
    """a-12 restores all bytes and history-directory presence after a write error."""
    history = b"# H\nuno\n" if history_state == "con_historial" else None
    paths = _arch_setup(tmp_path, history=history)
    repo = _arch_repo(tmp_path)
    before = _arch_snapshot(tmp_path, paths)
    real = baa._write_bytes
    calls: list[Path] = []

    def failing(path: Path, data: bytes) -> None:
        calls.append(path)
        if len(calls) == failure_at:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"1234567")
            raise OSError("injected write failure")
        real(path, data)

    monkeypatch.setattr(baa, "_write_bytes", failing)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 1
    assert _arch_snapshot(tmp_path, paths) == before
    assert len({*calls[:failure_at]}) == failure_at
    assert "same bytes as before" in capsys.readouterr().err


@pytest.mark.parametrize("failure_at", [1, 2, 3], ids=["1", "2", "3"])
def test_090z_a12_silent_bad_write_is_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_at: int
) -> None:
    """a-12 detects a successful write that stores different bytes."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    before = _arch_snapshot(tmp_path, paths)
    real = baa._write_bytes
    count = 0

    def silent_bad(path: Path, data: bytes) -> None:
        nonlocal count
        count += 1
        if count == failure_at:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"bad bytes")
            return
        real(path, data)

    monkeypatch.setattr(baa, "_write_bytes", silent_bad)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 1
    assert _arch_snapshot(tmp_path, paths) == before


def test_090z_a12_interruption_restores_everything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """a-12 propagates KeyboardInterrupt after restoring all archive files."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    before = _arch_snapshot(tmp_path, paths)
    real = baa._write_bytes
    count = 0
    calls: list[Path] = []

    def interrupt(path: Path, data: bytes) -> None:
        nonlocal count
        calls.append(path)
        count += 1
        if count == 3:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"1234567")
            raise KeyboardInterrupt
        real(path, data)

    monkeypatch.setattr(baa, "_write_bytes", interrupt)
    with pytest.raises(KeyboardInterrupt):
        baa.main(_arch_done_args(tmp_path, repo["asunto"]))
    assert _arch_snapshot(tmp_path, paths) == before
    assert len(calls) == 3
    assert len(set(calls)) == 3
    assert "same bytes as before" in capsys.readouterr().err


@pytest.mark.parametrize("restore_mode", ["callada", "lanza"], ids=["callada", "lanza"])
def test_090z_a13_failed_restore_is_told(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restore_mode: str,
) -> None:
    """a-13 names only the archive file whose restoration failed."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    real_write = baa._write_bytes
    writes = 0

    def failing_write(path: Path, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 3:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"1234567")
            raise OSError("injected write failure")
        real_write(path, data)

    real_restore = baa._restore_bytes

    def failing_restore(path: Path, original: bytes | None) -> None:
        if path == paths["done"]:
            if restore_mode == "lanza":
                raise OSError("restore failed")
            return
        real_restore(path, original)

    monkeypatch.setattr(baa, "_write_bytes", failing_write)
    monkeypatch.setattr(baa, "_restore_bytes", failing_restore)
    before_backlog = paths["backlog"].read_bytes()
    before_history = (
        paths["history"].read_bytes() if paths["history"].exists() else None
    )
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 1
    error = capsys.readouterr().err
    assert paths["backlog"].read_bytes() == before_backlog
    assert (
        paths["history"].read_bytes() if paths["history"].exists() else None
    ) == before_history
    assert "restore incomplete:" in error and str(paths["done"]) in error
    assert "same bytes as before" not in error
    assert str(paths["backlog"]) not in error
    assert str(paths["history"]) not in error


def test_090z_a13_restore_error_with_good_bytes_is_not_alarmed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """a-13 does not alarm when a restore error leaves the correct bytes."""
    paths = _arch_setup(tmp_path)
    repo = _arch_repo(tmp_path)
    real_write = baa._write_bytes
    writes = 0

    def failing_write(path: Path, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 3:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"1234567")
            raise OSError("injected write failure")
        real_write(path, data)

    real_restore = baa._restore_bytes

    def good_restore(path: Path, original: bytes | None) -> None:
        real_restore(path, original)
        if path == paths["done"]:
            raise OSError("restore reported late")

    before_backlog = paths["backlog"].read_bytes()
    before_history = (
        paths["history"].read_bytes() if paths["history"].exists() else None
    )
    monkeypatch.setattr(baa, "_write_bytes", failing_write)
    monkeypatch.setattr(baa, "_restore_bytes", good_restore)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 1
    error = capsys.readouterr().err
    assert paths["backlog"].read_bytes() == before_backlog
    assert (
        paths["history"].read_bytes() if paths["history"].exists() else None
    ) == before_history
    assert "same bytes as before" in error
    assert "restore incomplete:" not in error


@pytest.mark.parametrize(
    "history_kind",
    ["historial_lf", "historial_crlf", "historial_ausente"],
    ids=["historial_lf", "historial_crlf", "historial_ausente"],
)
def test_090z_a14_each_file_keeps_its_line_ending(
    tmp_path: Path, history_kind: str
) -> None:
    """a-14 preserves the independent line ending of each archive file."""
    history = {
        "historial_lf": b"# H\nuno\n",
        "historial_crlf": b"# H\r\nuno\r\n",
        "historial_ausente": None,
    }[history_kind]
    paths = _arch_setup(tmp_path, eol=b"\n", done_eol=b"\r\n", history=history)
    repo = _arch_repo(tmp_path)
    before_done = paths["done"].read_bytes()
    before_history = (
        paths["history"].read_bytes() if paths["history"].exists() else None
    )
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    assert b"\r" not in paths["backlog"].read_bytes()
    archived = _arch_completed_row(_ARCH_ROW, repo["asunto"]).encode()
    assert paths["done"].read_bytes() == before_done + archived + b"\r\n"
    history_eol = b"\n" if history_kind != "historial_crlf" else b"\r\n"
    expected_history = (
        b"# Historial de WOT-2026-590\n\n" + _arch_block(_ARCH_ROW, b"\n")
        if before_history is None
        else before_history + history_eol + _arch_block(_ARCH_ROW, history_eol)
    )
    assert paths["history"].read_bytes() == expected_history


def test_090z_a14_done_without_final_newline(tmp_path: Path) -> None:
    """a-14 inserts the archive ending before a final unterminated row."""
    paths = _arch_setup(tmp_path, done_eol=b"\r\n")
    before_done = paths["done"].read_bytes().rstrip(b"\r\n")
    paths["done"].write_bytes(before_done)
    repo = _arch_repo(tmp_path)
    assert baa.main(_arch_done_args(tmp_path, repo["asunto"])) == 0
    archived = _arch_completed_row(_ARCH_ROW, repo["asunto"]).encode()
    assert paths["done"].read_bytes() == before_done + b"\r\n" + archived + b"\r\n"


def test_090z_a17_prompt_documents_the_mode() -> None:
    """a-17 documents both archive commands and all three git additions."""
    root = Path(baa.__file__).resolve().parents[1]
    lines = (
        (root / "prompts" / "backlog_admit.md").read_text(encoding="utf-8").splitlines()
    )
    start = next(index for index, line in enumerate(lines) if "(WOT-2026-090z)" in line)
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].startswith("## ")
        ),
        len(lines),
    )
    section = lines[start:end]
    commands: list[str] = []
    in_bash = False
    current = ""
    for line in section:
        if line.strip() == "```bash":
            in_bash = True
            continue
        if in_bash and line.strip() == "```":
            in_bash = False
            continue
        if in_bash:
            if not current:
                current = line.strip()
            else:
                current += " " + line.strip()
            if not current.endswith("\\"):
                commands.append(current.replace("\\", ""))
                current = ""
    archive_commands = [
        shlex.split(command)
        for command in commands
        if "backlog_admit_atomic.py" in command
    ]
    assert len(archive_commands) == 2
    expected = [
        {
            token
            for token in _arch_done_args(Path("."), "0" * 40)
            if token.startswith("--")
        },
        {token for token in _arch_super_args(Path(".")) if token.startswith("--")},
    ]
    assert [
        {token for token in command if token.startswith("--")}
        for command in archive_commands
    ] == expected
    git_add = next(command for command in commands if command.startswith("git add "))
    assert {
        ".agent/collaboration/backlog.md",
        ".agent/collaboration/_archive/backlog_done.md",
        ".agent/collaboration/ticket_history/WOT-2026-XXXXx.md",
    } <= set(shlex.split(git_add)[2:])


def test_090z_a17_activity_map_anchor_still_holds() -> None:
    """a-17 keeps the text cited by A-13 at the start of one prompt line only."""
    root = Path(baa.__file__).resolve().parents[1]
    activity = (
        (root / "prompts" / "vuelo_pilares_views" / "ACTIVITY_MAP.md")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    row = next(line for line in activity if line.startswith("| A-13 |"))
    route, _, cited = row.split("|")[3].strip().partition("#")
    assert route == "prompts/backlog_admit.md"
    prompt_lines = (root / route).read_text(encoding="utf-8").splitlines()
    starts = [line for line in prompt_lines if line.lstrip().startswith(cited)]
    assert len(starts) == 1, (cited, starts)


def test_090z_a17_router_is_up_to_date() -> None:
    """a-17 confirms the generated skill router has no stale index."""
    from scripts.discover_skills import check_router_stale

    root = Path(baa.__file__).resolve().parents[1]
    assert check_router_stale(root) == (False, "")
