#!/usr/bin/env python3
"""Atomically admit a short backlog row and its extracted ticket artifacts.

Before: payload files contain one short backlog row, one draft contract block,
and non-empty history for a new canonical ticket id.
During: preconditions are checked without writing, then the three destination
files are written as one logical transaction with byte-exact rollback.
After: success returns zero; any validation or write failure returns non-zero
and leaves every destination byte-identical to its pre-call state.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import sys
from pathlib import Path


_TICKET_ID_RE = re.compile(r"^[A-Z]{2,5}-\d{4}-\d{3}[a-z]{1,2}$")
_DRAFT_LABELS = ("ticket_id", "Premise", "DoD", "Depende de")
_VISTA_HEADER = "## Vista rapida"


def _read_utf8_lf(path: Path) -> str:
    """Read text as UTF-8 without BOM and normalize line endings.

    Before: ``path`` names an existing text file.
    During: bytes are decoded without accepting a BOM and CRLF/CR are mapped to
        LF so every newly written artifact has the declared encoding.
    After: clean text is returned, or a descriptive exception is raised.
    """
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"UTF-8 BOM not allowed: {path}")
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _write_bytes(path: Path, data: bytes) -> None:
    """Write bytes at the transaction seam used by atomicity tests.

    Before: ``path`` is a destination and ``data`` is clean UTF-8/LF bytes.
    During: missing parents are created and the bytes are written once.
    After: the destination contains exactly ``data`` unless the filesystem
        raises; tests may monkeypatch this function to inject a failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _restore_bytes(path: Path, original: bytes | None) -> None:
    """Restore one destination without using the injectable forward writer."""
    if original is None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(original)


def _resolve_input(project_root: Path, raw: str) -> Path:
    """Resolve a payload path relative to the project root when needed."""
    path = Path(raw)
    return path if path.is_absolute() else project_root / path


def _reject_escaped_pipe(ticket_id: str, row: str) -> None:
    """Reject escaped pipes because backlog cells are split literally.

    Before: ``row`` is a candidate backlog row for ``ticket_id``.
    During: the literal escaped-pipe sequence is checked without normalizing
        the payload.
    After: valid rows return; escaped pipes raise the admission error.
    """
    if r"\|" in row:
        raise ValueError(
            f"{ticket_id}: escaped pipe: readers split on the pipe as-is; "
            "remove the pipe or write it in words. If a cell ends in a "
            "backslash, add a space before the separator."
        )


def _table_body_span(lines: list[str]) -> tuple[int, int]:
    """Return the insertion span for the Vista rapida table body."""
    try:
        section = next(
            i for i, line in enumerate(lines) if line.strip() == _VISTA_HEADER
        )
    except StopIteration as exc:
        raise ValueError("backlog lacks '## Vista rapida'") from exc
    header = None
    for index in range(section + 1, len(lines)):
        stripped = lines[index].strip()
        if stripped.startswith("## "):
            break
        if stripped.startswith("| Prioridad"):
            header = index
            break
    if header is None:
        raise ValueError("backlog lacks the Vista rapida table header")
    if header + 1 >= len(lines) or not lines[header + 1].strip().startswith("|"):
        raise ValueError("backlog lacks the Vista rapida table separator")
    end = len(lines)
    for index in range(header + 2, len(lines)):
        if not lines[index].strip() or lines[index].strip().startswith("## "):
            end = index
            break
    return header + 2, end


def _row_has_ticket(lines: list[str], ticket_id: str) -> bool:
    """Return whether the ticket cell already exists in the live table."""
    start, end = _table_body_span(lines)
    for line in lines[start:end]:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[1] == ticket_id:
            return True
    return False


def _insert_row(backlog: str, row: str, ticket_id: str) -> str:
    """Insert a validated row at the end of the live table body."""
    lines = backlog.splitlines()
    _start, end = _table_body_span(lines)
    if _row_has_ticket(lines, ticket_id):
        raise ValueError(f"duplicate ticket id in backlog: {ticket_id}")
    lines.insert(end, row.strip())
    return "\n".join(lines).rstrip("\n") + "\n"


def _append_block(contracts: str, block: str) -> str:
    """Append a draft contract block with exactly one separating newline."""
    base = contracts.rstrip("\n")
    return f"{base}\n\n{block.strip()}\n"


def _suffix(ticket_id: str) -> str:
    """Return the upper-case suffix used by the T-* contract heading."""
    parts = ticket_id.split("-", 2)
    if len(parts) != 3:
        raise ValueError(f"invalid ticket id: {ticket_id}")
    return parts[2].upper()


def _validate_row_payload(ticket_id: str, row: str) -> None:
    """Validate the short backlog row payload."""
    if len(row.splitlines()) != 1 or not row.strip().startswith("|"):
        raise ValueError("row payload must contain exactly one markdown row")
    _reject_escaped_pipe(ticket_id, row)
    for literal in (
        f"| {ticket_id} |",
        f"Contrato: ticket_contracts.md#{ticket_id}",
        f"Historial: ticket_history/{ticket_id}.md",
    ):
        if literal not in row:
            raise ValueError(f"row payload missing literal: {literal}")


def _validate_contract_payload(ticket_id: str, block: str) -> None:
    """Validate the emitted draft contract block payload."""
    expected_heading = f"## T-{_suffix(ticket_id)}-001 -- {ticket_id}:"
    if expected_heading not in block:
        raise ValueError(f"contract payload missing heading: {expected_heading}")
    for literal in (f"**ticket_id:** {ticket_id}", "**status:** draft"):
        if literal not in block:
            raise ValueError(f"contract payload missing literal: {literal}")
    for label in _DRAFT_LABELS:
        if not re.search(rf"(?im)^\s*(?:[-*]\s+)?\*\*{re.escape(label)}:\*\*", block):
            raise ValueError(f"contract payload missing field label: {label}")


def _validate_payloads(ticket_id: str, row: str, block: str, history: str) -> None:
    """Validate all payload literals before any destination write."""
    if not _TICKET_ID_RE.fullmatch(ticket_id):
        raise ValueError(f"invalid canonical ticket id: {ticket_id}")
    _validate_row_payload(ticket_id, row)
    _validate_contract_payload(ticket_id, block)
    if not history.strip():
        raise ValueError("history payload must not be empty")


def admit(
    project_root: Path,
    ticket_id: str,
    row_file: Path,
    contract_file: Path,
    history_file: Path,
) -> None:
    """Validate and atomically admit one extracted ticket.

    Before: destination files exist, the history target is absent, and the
        payloads satisfy C-1/C-2 literals.
    During: original bytes are captured, candidate content is prepared in
        memory, and writes occur backlog -> contracts -> history.
    After: all three outputs exist on success; on any write exception all
        original bytes and the original history absence are restored.
    """
    project_root = project_root.resolve()
    backlog_path = project_root / ".agent" / "collaboration" / "backlog.md"
    contracts_path = project_root / ".agent" / "planning" / "ticket_contracts.md"
    history_path = (
        project_root / ".agent" / "collaboration" / "ticket_history" / f"{ticket_id}.md"
    )
    if not backlog_path.is_file() or not contracts_path.is_file():
        raise ValueError("backlog.md and ticket_contracts.md must already exist")
    row = _read_utf8_lf(row_file)
    block = _read_utf8_lf(contract_file)
    history = _read_utf8_lf(history_file)
    _validate_payloads(ticket_id, row, block, history)
    backlog = _read_utf8_lf(backlog_path)
    contracts = _read_utf8_lf(contracts_path)
    if _row_has_ticket(backlog.splitlines(), ticket_id):
        raise ValueError(f"duplicate ticket id in backlog: {ticket_id}")
    if re.search(
        rf"(?m)^\s*(?:[-*]\s+)?\*\*ticket_id:\*\*\s*{re.escape(ticket_id)}\s*$",
        contracts,
    ):
        raise ValueError(f"duplicate ticket id in ticket_contracts.md: {ticket_id}")
    if history_path.exists():
        raise ValueError(f"duplicate ticket history: {history_path}")

    original: dict[Path, bytes | None] = {
        backlog_path: backlog_path.read_bytes(),
        contracts_path: contracts_path.read_bytes(),
        history_path: None,
    }
    prepared = {
        backlog_path: _insert_row(backlog, row, ticket_id).encode("utf-8"),
        contracts_path: _append_block(contracts, block).encode("utf-8"),
        history_path: (history.rstrip("\n") + "\n").encode("utf-8"),
    }
    try:
        for path, data in prepared.items():
            _write_bytes(path, data)
    except Exception:
        for path, data in original.items():
            _restore_bytes(path, data)
        with contextlib.suppress(OSError):
            history_path.parent.rmdir()
        raise


def _amended_row(ticket_id: str, row_file: Path) -> bytes:
    """Read and validate the replacement backlog row."""
    row = _read_utf8_lf(row_file)
    if len(row.splitlines()) != 1:
        raise ValueError("row payload must contain exactly one markdown row")
    _reject_escaped_pipe(ticket_id, row)
    row_stripped = row.strip()
    cells = (
        row_stripped.split("|")[1:-1]
        if row_stripped.startswith("|") and row_stripped.endswith("|")
        else []
    )
    if len(cells) != 8:
        raise ValueError("row payload must have eight columns")
    if cells[1].strip() != ticket_id:
        raise ValueError("row payload has wrong ticket cell")
    return row_stripped.encode()


def _ficha_payload(ticket_id: str, ficha_file: Path) -> bytes:
    """Read and validate the ficha payload without normalizing its bytes."""
    if ficha_file.name != f"FICHA_{ticket_id}.md":
        raise ValueError("ficha name must be FICHA_<ticket_id>.md")
    ficha_bytes = ficha_file.read_bytes()
    if ficha_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError("ficha must not contain a UTF-8 BOM")
    if ticket_id not in ficha_bytes.decode("utf-8"):
        raise ValueError(f"ficha does not mention {ticket_id}")
    return ficha_bytes


def _find_live_row(backlog: bytes, ticket_id: str) -> int:
    """Find the only live row for ``ticket_id`` by byte-line index."""
    text_lines = backlog.decode("utf-8").split("\n")
    start, end = _table_body_span(text_lines)
    live_indices = []
    for index in range(start, end):
        cells = [
            cell.strip() for cell in text_lines[index].strip().strip("|").split("|")
        ]
        if len(cells) >= 2 and cells[1] == ticket_id:
            live_indices.append(index)
    if len(live_indices) != 1:
        raise ValueError(
            f"expected exactly one live row for {ticket_id}, found {len(live_indices)}"
        )
    return live_indices[0]


def _replace_live_row(
    backlog: bytes, ticket_id: str, new_line: bytes, expected_sha256: str
) -> tuple[bytes, bytes]:
    """Check the live-row fingerprint and return the replaced backlog."""
    import hashlib

    lines = backlog.split(b"\n")
    live_index = _find_live_row(backlog, ticket_id)
    live_line = lines[live_index]
    if live_line.endswith(b"\r"):
        live_line = live_line[:-1]
    fingerprint = hashlib.sha256(live_line).hexdigest()
    if fingerprint != expected_sha256.strip().lower():
        raise ValueError(
            "fingerprint mismatch; reread the live row and recalculate its fingerprint"
        )
    if new_line == live_line:
        raise ValueError("new row is identical to the live row")
    lines[live_index] = new_line + (
        b"\r" if backlog.split(b"\n")[live_index].endswith(b"\r") else b""
    )
    return b"\n".join(lines), live_line


def _amended_history(
    old: bytes | None, ticket_id: str, live_line: bytes, signature: str
) -> bytes:
    """Build history bytes using the history file's dominant line ending."""
    if old is None:
        eol = b"\n"
        result = f"# Historial de {ticket_id}".encode() + eol * 2
    else:
        eol = (
            b"\r\n"
            if old.count(b"\r\n") > old.count(b"\n") - old.count(b"\r\n")
            else b"\n"
        )
        result = old
        if not old.endswith(b"\n"):
            result += eol
        result += eol
    return result + (
        f"## Fila de backlog.md antes de la enmienda ({signature})".encode()
        + eol * 2
        + b"```"
        + eol
        + live_line
        + eol
        + b"```"
        + eol
    )


def _write_amendment(
    prepared: dict[Path, bytes],
    original: dict[Path, bytes | None],
    history_dir: Path,
    history_dir_existed: bool,
) -> None:
    """Write amendment outputs and restore them after any write exception."""
    try:
        for path, data in prepared.items():
            _write_bytes(path, data)
    except BaseException:
        for path, data in original.items():
            _restore_bytes(path, data)
        if not history_dir_existed:
            with contextlib.suppress(OSError):
                history_dir.rmdir()
        raise


def amend(
    project_root: Path,
    ticket_id: str,
    row_file: Path,
    ficha_file: Path,
    expected_sha256: str,
    signature: str,
) -> None:
    """Amend one live backlog row and preserve its previous bytes.

    Before: the three destination paths and all amendment payloads are valid.
    During: every candidate byte string is prepared before the first write;
        writes are rolled back in destination order after any BaseException.
    After: the live row, ficha, and ticket history reflect the amendment, or
        all original files and directory presence are restored exactly.
    """
    project_root = project_root.resolve()
    collab = project_root / ".agent" / "collaboration"
    backlog_path = collab / "backlog.md"
    ficha_dest = collab / f"FICHA_{ticket_id}.md"
    history_path = collab / "ticket_history" / f"{ticket_id}.md"
    history_dir = history_path.parent
    history_dir_existed = history_dir.exists()
    if not signature.strip() or signature.splitlines() != [signature]:
        raise ValueError("signature must be one non-empty line")

    new_line = _amended_row(ticket_id, row_file)
    ficha_bytes = _ficha_payload(ticket_id, ficha_file)

    backlog_bytes = backlog_path.read_bytes()
    new_backlog, live_line = _replace_live_row(
        backlog_bytes, ticket_id, new_line, expected_sha256
    )

    old_history = history_path.read_bytes() if history_path.exists() else None
    new_history = _amended_history(old_history, ticket_id, live_line, signature)
    original: dict[Path, bytes | None] = {
        backlog_path: backlog_bytes,
        ficha_dest: ficha_dest.read_bytes() if ficha_dest.exists() else None,
        history_path: old_history,
    }
    prepared = {
        backlog_path: new_backlog,
        ficha_dest: ficha_bytes,
        history_path: new_history,
    }
    _write_amendment(prepared, original, history_dir, history_dir_existed)


def _check_mode_arguments(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Validate mutually exclusive admission and amendment arguments."""
    alta = (
        ("--contract-file", args.contract_file),
        ("--history-file", args.history_file),
    )
    enmienda = (
        ("--ficha-file", args.ficha_file),
        ("--fila-antes-sha256", args.fila_antes_sha256),
        ("--firma", args.firma),
    )
    required, prohibited = (enmienda, alta) if args.enmendar else (alta, enmienda)
    for name, value in prohibited:
        if value is not None:
            if args.enmendar:
                parser.error(f"argument {name} is not allowed with --enmendar")
            parser.error(f"argument {name} requires --enmendar")
    missing = [name for name, value in required if value is None]
    if missing:
        parser.error("the following arguments are required: " + ", ".join(missing))


def main(argv: list[str] | None = None) -> int:
    """Parse the atomic admission CLI and return a process-style status code."""
    parser = argparse.ArgumentParser(
        description="Atomically admit or amend extracted backlog prose"
    )
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--ticket-id", required=True)
    parser.add_argument("--row-file", required=True)
    parser.add_argument("--contract-file")
    parser.add_argument("--history-file")
    parser.add_argument("--enmendar", action="store_true")
    parser.add_argument("--ficha-file")
    parser.add_argument("--fila-antes-sha256")
    parser.add_argument("--firma")
    args = parser.parse_args(argv)
    _check_mode_arguments(parser, args)
    root = Path(args.project_root).resolve()
    try:
        if args.enmendar:
            amend(
                root,
                args.ticket_id,
                _resolve_input(root, args.row_file),
                _resolve_input(root, args.ficha_file),
                args.fila_antes_sha256,
                args.firma,
            )
        else:
            admit(
                root,
                args.ticket_id,
                _resolve_input(root, args.row_file),
                _resolve_input(root, args.contract_file),
                _resolve_input(root, args.history_file),
            )
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"[backlog-admit] ERROR: {exc}", file=sys.stderr)
        return 1
    action = "amended" if args.enmendar else "admitted"
    print(f"[backlog-admit] OK: {action} {args.ticket_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
