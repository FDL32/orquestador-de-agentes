"""Hermetic contract tests for WOT-2026-090a backlog prose extraction.

Before: each test creates only a small destination fixture under ``tmp_path``.
During: the atomic admission script, draft validator, backlog lint, and
consumer parser are exercised through their public module APIs.
After: no test mutates the real destination or requires network access.
"""

from __future__ import annotations

import hashlib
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
