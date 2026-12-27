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


def _line_eol(data: bytes) -> bytes:
    """Return the dominant line ending, defaulting to LF.

    Before: ``data`` is the byte content of a text destination.
    During: CRLF and bare-LF counts are compared without normalizing data.
    After: the dominant ending is returned, or LF when no ending is present.
    """
    crlf = data.count(b"\r\n")
    bare_lf = data.count(b"\n") - crlf
    return b"\r\n" if crlf > bare_lf else b"\n"


def _reject_mixed_line_endings(path: Path, data: bytes) -> None:
    """Reject a destination containing CRLF and bare LF together.

    Before: ``data`` is the byte content read from ``path``.
    During: CRLF bytes are excluded before checking for bare LF bytes.
    After: clean line endings return; mixed endings raise ``ValueError``.
    """
    if b"\r\n" in data and b"\n" in data.replace(b"\r\n", b""):
        raise ValueError(f"mixed line endings: {path}")


def _mentions_ticket(text: str, ticket_id: str) -> bool:
    """Return whether ``text`` mentions the ticket as a standalone id.

    Before: ``text`` and ``ticket_id`` are decoded ticket content.
    During: word and hyphen boundaries are enforced around the escaped id.
    After: the boolean indicates an exact standalone mention.
    """
    return re.search(rf"(?<![\w-]){re.escape(ticket_id)}(?![\w-])", text) is not None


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
    old: bytes | None,
    ticket_id: str,
    live_line: bytes,
    signature: str,
    title: str | None = None,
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
    heading = title or f"## Fila de backlog.md antes de la enmienda ({signature})"
    return result + (
        heading.encode() + eol * 2 + b"```" + eol + live_line + eol + b"```" + eol
    )


def _archive_history_has_row(old: bytes | None, live_line: bytes) -> bool:
    """Detect an existing archive block containing the exact live row.

    Before: ``old`` is the current history or ``None`` and ``live_line`` has no
        line ending.
    During: only blocks headed as archive records are inspected after LF
        normalization; amendment blocks are ignored.
    After: ``True`` means the exact row is already archived.
    """
    if old is None:
        return False
    text = old.decode("utf-8").replace("\r\n", "\n")
    row = live_line.decode("utf-8")
    marker = "## Fila de backlog.md antes de archivar ("
    for start in (match.start() for match in re.finditer(re.escape(marker), text)):
        end = text.find("\n## ", start + len(marker))
        block = text[start:] if end < 0 else text[start:end]
        if f"\n{row}\n" in block:
            return True
    return False


def _archive_dependency_cell(cell: str, ticket_id: str) -> str:
    """Remove one exact dependency while preserving remaining separators.

    Before: ``cell`` is the dependency cell of a valid live row.
    During: exact elements and their adjacent separators are removed.
    After: remaining text keeps its order, or becomes ``-`` when empty.
    """
    parts = re.split(r"([,;])", cell)
    remove = [
        index for index in range(0, len(parts), 2) if parts[index].strip() == ticket_id
    ]
    if not remove:
        return cell
    for index in reversed(remove):
        if index == 0:
            del parts[index : min(index + 2, len(parts))]
        else:
            del parts[index - 1 : index + 1]
    remaining = "".join(parts).strip()
    if not remaining:
        remaining = "-"
    leading = cell[: len(cell) - len(cell.lstrip())]
    trailing = cell[len(cell.rstrip()) :]
    return leading + remaining + trailing


def _archive_git_commit(repo: Path, ticket_id: str, sha: str) -> None:
    """Validate that ``sha`` is an integrated commit for ``ticket_id``.

    Before: the repository path, ticket id, and candidate sha are supplied.
    During: git verifies identity, ancestry, subject, and Ticket trailers.
    After: a matching integrated commit returns; otherwise ``ValueError`` is raised.
    """
    import os
    import subprocess

    if re.fullmatch(r"[0-9a-fA-F]{40}", sha) is None:
        raise ValueError("--sha must be exactly 40 hexadecimal characters")
    expected = sha.lower()
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }

    def run(*arguments: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(repo), *arguments],  # noqa: S607
            capture_output=True,
            env=env,
            check=False,
        )

    verified = run("rev-parse", "--verify", "--quiet", f"{expected}^{{commit}}")
    actual = verified.stdout.decode("utf-8", errors="replace").strip().lower()
    if verified.returncode != 0 or actual != expected:
        raise ValueError("sha is not a commit of --repo-entrega")
    if run("merge-base", "--is-ancestor", expected, "HEAD").returncode != 0:
        raise ValueError("sha is not reachable from the delivery repository HEAD")
    subject = run("-c", "log.showSignature=false", "log", "-1", "--format=%s", expected)
    subject_text = subject.stdout.decode("utf-8", errors="replace").rstrip("\r\n")
    trailers = run(
        "-c",
        "log.showSignature=false",
        "log",
        "-1",
        "--format=%(trailers:key=Ticket,valueonly)",
        expected,
    )
    trailer_lines = trailers.stdout.decode("utf-8", errors="replace").splitlines()
    if not (
        subject_text.startswith(f"{ticket_id}:")
        or any(line.strip() == ticket_id for line in trailer_lines)
    ):
        raise ValueError("commit belongs to another ticket")


def _archive_row_line(
    cells: list[bytes], completed: bool, final_value: str, text: str | None
) -> bytes:
    """Build the archived row while changing only its allowed cells.

    Before: ``cells`` are the validated pending row cells and terminal data is validated.
    During: status, optional title, and final cells are replaced in memory.
    After: one UTF-8 row with all other cells byte-preserved is returned.
    """

    def replace_cell(cell: bytes, value: str) -> bytes:
        leading = cell[: len(cell) - len(cell.lstrip())]
        trailing = cell[len(cell.rstrip()) :]
        return leading + value.encode("utf-8") + trailing

    cells[4] = replace_cell(cells[4], "completed" if completed else "superseded")
    if text is not None:
        title = cells[2].decode("utf-8")
        leading = title[: len(title) - len(title.lstrip())]
        trailing = title[len(title.rstrip()) :]
        title_value = f"[{text}] {title.strip()}"
        cells[2] = (leading + title_value + trailing).encode("utf-8")
    cells[7] = replace_cell(cells[7], final_value)
    return b"|" + b"|".join(cells) + b"|"


def _archive_terminal_value(
    completed: bool,
    sha: str | None,
    repo_entrega: Path | None,
    texto_file: Path | None,
    message_id: str | None,
    ticket_id: str,
) -> tuple[str, str | None]:
    """Validate the selected terminal mode and return its final cell data.

    Before: exactly one archive final and its payload paths are selected.
    During: commit or replacement-text rules are checked without destination writes.
    After: the final cell value and optional substitution title are returned.
    """
    if completed:
        _archive_git_commit(repo_entrega, ticket_id, sha)
        return f"commit:{sha.lower()}", None
    replacement_text = _read_utf8_lf(texto_file)
    if (
        len(replacement_text.splitlines()) != 1
        or not replacement_text.strip()
        or "|" in replacement_text
    ):
        raise ValueError("--texto-file must contain one non-empty line without a pipe")
    if (
        re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            message_id,
        )
        is None
    ):
        raise ValueError("--message-id must be a UUID with hyphens")
    return f"external:usuario-{message_id}", replacement_text.strip()


def _archive_row_cells(line: bytes) -> list[bytes] | None:
    """Return exactly eight cells from a complete markdown table row.

    Before: ``line`` is a backlog row without its line ending.
    During: leading and trailing table delimiters and the cell count are checked.
    After: eight raw cells return; malformed rows return ``None``.
    """
    if not line.startswith(b"|") or not line.endswith(b"|"):
        return None
    cells = line.split(b"|")[1:-1]
    return cells if len(cells) == 8 else None


def _archive_dependency_updates(
    lines: list[bytes], start: int, end: int, live_index: int, ticket_id: str
) -> tuple[list[bytes], list[str]]:
    """Prepare dependency removals and collect all unsafe prose mentions.

    Before: table lines and the live-row index are still unchanged.
    During: exact dependency ids are removed while unsafe mentions accumulate.
    After: changed lines and ids return, or every unsafe row is rejected.
    """
    changed: list[str] = []
    offenders: list[str] = []
    mutable = list(lines)
    for index in range(start, end):
        raw_line = mutable[index].removesuffix(b"\r")
        if index == live_index or not raw_line.startswith(b"|"):
            continue
        cells = _archive_row_cells(raw_line)
        if cells is None:
            if _mentions_ticket(raw_line.decode("utf-8"), ticket_id):
                offenders.append(f"line {index + 1} (malformed row)")
            continue
        dependency = cells[5].decode("utf-8")
        elements = re.split(r"[,;]", dependency)
        if any(
            _mentions_ticket(element, ticket_id) and element.strip() != ticket_id
            for element in elements
        ):
            offenders.append(cells[1].strip().decode("utf-8"))
            continue
        if any(element.strip() == ticket_id for element in elements):
            cells[5] = _archive_dependency_cell(dependency, ticket_id).encode("utf-8")
            mutable[index] = (
                b"|"
                + b"|".join(cells)
                + b"|"
                + (b"\r" if lines[index].endswith(b"\r") else b"")
            )
            changed.append(cells[1].strip().decode("utf-8"))
    if offenders:
        raise ValueError(
            f"rows mentioning {ticket_id} with other text must be amended first "
            "with --enmendar: " + ", ".join(offenders)
        )
    return mutable, changed


def _archive_prepared(
    project_root: Path,
    ticket_id: str,
    expected_sha256: str,
    signature: str,
    completed: bool,
    sha: str | None,
    repo_entrega: Path | None,
    texto_file: Path | None,
    message_id: str | None,
) -> tuple[dict[Path, bytes], dict[Path, bytes | None], list[str], Path, bool]:
    """Validate and prepare all archive outputs without writing.

    Before: destination bytes and archive arguments are available.
    During: rows, dependencies, git/text evidence, and history are assembled in memory.
    After: prepared outputs, originals, changed ids, and directory state are returned.
    """
    import hashlib

    root = project_root.resolve()
    collab = root / ".agent" / "collaboration"
    backlog_path = collab / "backlog.md"
    done_path = collab / "_archive" / "backlog_done.md"
    history_path = collab / "ticket_history" / f"{ticket_id}.md"
    if not signature.strip() or signature.splitlines() != [signature]:
        raise ValueError("signature must be one non-empty line")
    backlog = backlog_path.read_bytes()
    done = done_path.read_bytes()
    _reject_mixed_line_endings(backlog_path, backlog)
    _reject_mixed_line_endings(done_path, done)
    live_index = _find_live_row(backlog, ticket_id)
    backlog_lines = backlog.split(b"\n")
    live_line = backlog_lines[live_index].removesuffix(b"\r")
    if hashlib.sha256(live_line).hexdigest() != expected_sha256.strip().lower():
        raise ValueError(
            "fingerprint mismatch; reread the live row and recalculate its fingerprint"
        )
    archived_cells = _archive_row_cells(live_line)
    if archived_cells is None:
        raise ValueError(f"live row for {ticket_id} must have eight columns")
    if archived_cells[4].strip() != b"pending":
        raise ValueError(f"live row for {ticket_id} is not pending")
    for line in done.splitlines():
        if not line.startswith(b"|"):
            continue
        cells = line.split(b"|")[1:-1]
        if len(cells) >= 2 and ticket_id in {
            cells[0].strip().decode("utf-8"),
            cells[1].strip().decode("utf-8"),
        }:
            raise ValueError(f"ticket already archived: {ticket_id}")
    final_value, replacement_text = _archive_terminal_value(
        completed, sha, repo_entrega, texto_file, message_id, ticket_id
    )
    old_history = history_path.read_bytes() if history_path.exists() else None
    if _archive_history_has_row(old_history, live_line):
        raise ValueError(f"archive history already contains the live row: {ticket_id}")

    start, end = _table_body_span(backlog.decode("utf-8").split("\n"))
    mutable, changed = _archive_dependency_updates(
        backlog_lines, start, end, live_index, ticket_id
    )

    archived = _archive_row_line(
        archived_cells, completed, final_value, replacement_text
    )
    if live_index == len(mutable) - 1 and not backlog.endswith((b"\n", b"\r")):
        mutable[live_index - 1] += b"\n"
    mutable.pop(live_index)
    new_backlog = b"\n".join(mutable)
    done_eol = _line_eol(done)
    new_done = (
        done
        + (b"" if done.endswith((b"\n", b"\r")) else done_eol)
        + archived
        + done_eol
    )
    new_history = _amended_history(
        old_history,
        ticket_id,
        live_line,
        signature,
        title=f"## Fila de backlog.md antes de archivar ({signature})",
    )
    originals: dict[Path, bytes | None] = {
        done_path: done,
        history_path: old_history,
        backlog_path: backlog,
    }
    prepared = {
        done_path: new_done,
        history_path: new_history,
        backlog_path: new_backlog,
    }
    return (
        prepared,
        originals,
        changed,
        history_path.parent,
        history_path.parent.exists(),
    )


def _write_archive(
    prepared: dict[Path, bytes],
    original: dict[Path, bytes | None],
    history_dir: Path,
    history_dir_existed: bool,
) -> None:
    """Write archive outputs, verify bytes, and restore on every failure.

    Before: all three candidate byte strings and originals are prepared.
    During: outputs are written in contract order, reread, and rolled back.
    After: matching bytes remain, or the original error reports restoration state.
    """
    try:
        for path in prepared:
            _write_bytes(path, prepared[path])
        for path, expected in prepared.items():
            if path.read_bytes() != expected:
                raise ValueError(f"post-write bytes differ: {path}")
    except BaseException as exc:
        detail = _restore_archive(original, history_dir, history_dir_existed)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            print(f"[backlog-admit] ERROR: {exc}; {detail}", file=sys.stderr)
            raise
        if isinstance(exc, Exception):
            raise ValueError(f"{exc}; {detail}") from exc
        raise


def _restore_archive(
    original: dict[Path, bytes | None], history_dir: Path, history_dir_existed: bool
) -> str:
    """Restore every archive destination and report byte-exact verification.

    Before: original bytes and directory-presence state are captured.
    During: every file is restored and then reread independently.
    After: a same-bytes or restore-incomplete diagnostic is returned.
    """
    for path, data in original.items():
        with contextlib.suppress(BaseException):
            _restore_bytes(path, data)
    if not history_dir_existed:
        with contextlib.suppress(OSError):
            history_dir.rmdir()
    differing: list[str] = []
    for path, expected in original.items():
        try:
            actual = path.read_bytes() if path.exists() else None
        except OSError:
            actual = object()
        if actual != expected:
            differing.append(str(path))
    if differing:
        return "restore incomplete: " + ", ".join(differing)
    return "same bytes as before"


def archive(
    project_root: Path,
    ticket_id: str,
    expected_sha256: str,
    signature: str,
    completed: bool,
    sha: str | None = None,
    repo_entrega: Path | None = None,
    texto_file: Path | None = None,
    message_id: str | None = None,
) -> list[str]:
    """Archive one pending row and update exact dependencies atomically.

    Before: archive arguments identify one valid terminal operation.
    During: all outputs are prepared in memory and committed through one seam.
    After: changed dependency ids return, or no destination is written.
    """
    prepared, original, changed, history_dir, history_dir_existed = _archive_prepared(
        project_root,
        ticket_id,
        expected_sha256,
        signature,
        completed,
        sha,
        repo_entrega,
        texto_file,
        message_id,
    )
    _write_archive(prepared, original, history_dir, history_dir_existed)
    return changed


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


def _check_archive_final_arguments(args: argparse.Namespace) -> None:
    """Validate the selected archive final and its payload arguments.

    Before: parsed archive arguments are available on ``args``.
    During: required and prohibited final-specific values are compared.
    After: valid combinations return; invalid combinations raise ``ValueError``.
    """
    if args.completada == args.sustituida:
        raise ValueError("exactly one of --completada or --sustituida is required")
    if args.completada:
        required = (("--sha", args.sha), ("--repo-entrega", args.repo_entrega))
        prohibited = (
            ("--texto-file", args.texto_file),
            ("--message-id", args.message_id),
        )
    else:
        required = (
            ("--texto-file", args.texto_file),
            ("--message-id", args.message_id),
        )
        prohibited = (("--sha", args.sha), ("--repo-entrega", args.repo_entrega))
    for name, value in required:
        if value is None:
            raise ValueError(
                f"argument {name} is required with the selected archive final"
            )
    for name, value in prohibited:
        if value is not None:
            raise ValueError(
                f"argument {name} is not allowed with the selected archive final"
            )


def _check_archive_arguments(args: argparse.Namespace) -> None:
    """Validate the archive-only command shape and terminal payload.

    Before: parsed arguments request archive mode.
    During: legacy inputs, common values, and final-specific inputs are checked.
    After: archive mode is valid or a descriptive ``ValueError`` is raised.
    """
    if args.enmendar:
        raise ValueError("argument --enmendar is not allowed with --archivar")
    for name, value in (
        ("--row-file", args.row_file),
        ("--contract-file", args.contract_file),
        ("--history-file", args.history_file),
        ("--ficha-file", args.ficha_file),
    ):
        if value is not None:
            raise ValueError(f"argument {name} is not allowed with --archivar")
    for name, value in (
        ("--fila-antes-sha256", args.fila_antes_sha256),
        ("--firma", args.firma),
    ):
        if value is None:
            raise ValueError(f"argument {name} is required with --archivar")
    _check_archive_final_arguments(args)


def _check_mode_arguments(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Validate mutually exclusive admission, amendment, and archive arguments."""
    archive_args = (
        ("--archivar", args.archivar),
        ("--completada", args.completada),
        ("--sustituida", args.sustituida),
        ("--sha", args.sha),
        ("--repo-entrega", args.repo_entrega),
        ("--texto-file", args.texto_file),
        ("--message-id", args.message_id),
    )
    if args.archivar:
        _check_archive_arguments(args)
        return

    for name, value in archive_args[1:]:
        if value is not None and value is not False:
            parser.error(f"argument {name} requires --archivar")
    if args.row_file is None:
        parser.error("the following arguments are required: --row-file")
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
        description="Atomically admit, amend or archive backlog rows"
    )
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--ticket-id", required=True)
    parser.add_argument("--row-file")
    parser.add_argument("--contract-file")
    parser.add_argument("--history-file")
    parser.add_argument("--enmendar", action="store_true")
    parser.add_argument("--ficha-file")
    parser.add_argument("--fila-antes-sha256")
    parser.add_argument("--firma")
    parser.add_argument("--archivar", action="store_true")
    parser.add_argument("--completada", action="store_true")
    parser.add_argument("--sustituida", action="store_true")
    parser.add_argument("--sha")
    parser.add_argument("--repo-entrega")
    parser.add_argument("--texto-file")
    parser.add_argument("--message-id")
    args = parser.parse_args(argv)
    try:
        _check_mode_arguments(parser, args)
    except ValueError as exc:
        print(f"[backlog-admit] ERROR: {exc}", file=sys.stderr)
        return 1
    root = Path(args.project_root).resolve()
    try:
        if args.archivar:
            changed = archive(
                root,
                args.ticket_id,
                args.fila_antes_sha256,
                args.firma,
                args.completada,
                args.sha,
                _resolve_input(root, args.repo_entrega)
                if args.repo_entrega is not None
                else None,
                _resolve_input(root, args.texto_file)
                if args.texto_file is not None
                else None,
                args.message_id,
            )
        elif args.enmendar:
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
    if args.archivar:
        print(f"[backlog-admit] OK: archived {args.ticket_id}")
        print(
            "[backlog-admit] dependencies updated: "
            + (", ".join(changed) if changed else "none")
        )
        return 0
    action = "amended" if args.enmendar else "admitted"
    print(f"[backlog-admit] OK: {action} {args.ticket_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
