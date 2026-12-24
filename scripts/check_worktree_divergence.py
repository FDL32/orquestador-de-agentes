#!/usr/bin/env python3
"""Detect divergence in memory records and prompts between two worktrees.

Before: two motor worktree roots are supplied by the caller.
During: archive records are compared by record key and fingerprint, while
        prompt files are compared by the SHA-256 digest of their exact bytes.
After: the script reports all differences without writing to either tree.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, TextIO


_MOTOR_ROOT = Path(__file__).resolve().parent.parent
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

from bus.portable_memory_archive import fingerprint, record_key  # noqa: E402


ARCHIVE_GLOB = ".agent/runtime/memory/archive/observations.*.jsonl"
PROMPTS_GLOB = "prompts/**/*.md"
Result = dict[str, Any]
RecordKey = tuple[Any, Any]


def _relative_files(worktree: Path, glob_pattern: str) -> dict[str, Path]:
    """Find regular files below one worktree.

    Before: ``worktree`` is a worktree root and ``glob_pattern`` is a relative
            glob for one comparison surface.
    During: enumerate matching regular files and convert filesystem failures
            into a path-bearing ``ValueError``.
    After: return a relative POSIX path map without modifying the filesystem.
    """
    files: dict[str, Path] = {}
    try:
        for path in worktree.glob(glob_pattern):
            is_file = path.is_file()
            if is_file:
                files[path.relative_to(worktree).as_posix()] = path
    except OSError as exc:
        raise ValueError(f"{worktree}: no se puede explorar: {exc}") from exc
    return files


def _load_archive_records(path: Path) -> dict[RecordKey, list[str]]:
    """Load every archive record grouped by key and fingerprint.

    Before: ``path`` names an archive JSONL file.
    During: read bytes, split only on LF, validate every non-empty JSON object,
            and retain duplicate fingerprints for each imported record key.
    After: return a map from each ``record_key`` to the list of every
           fingerprint seen under it (duplicates kept, file order); malformed
           or unreadable input raises ``ValueError`` with its path.
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{path}: no se puede leer: {exc}") from exc

    records: dict[RecordKey, list[str]] = {}
    for lineno, raw_line in enumerate(raw.split(b"\n"), 1):
        if not raw_line.strip():
            continue
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path}:{lineno}: UTF-8 invalido: {exc}") from exc
        try:
            record = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{path}:{lineno}: linea JSONL invalida: {exc}") from exc
        if not isinstance(record, dict):
            raise ValueError(f"{path}:{lineno}: el registro no es un objeto JSON")
        try:
            key = record_key(record)
            hash(key)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{path}:{lineno}: topic/source_ticket no usable como clave: {exc}"
            ) from exc
        try:
            record_fingerprint = fingerprint(record)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{path}:{lineno}: huella invalida: {exc}") from exc
        records.setdefault(key, []).append(record_fingerprint)
    return records


def _record_signal(relative_path: str, key: RecordKey) -> str:
    """Format the stable signal for one archive key.

    Before: ``relative_path`` and a validated imported ``record_key`` exist.
    During: convert the two key components to the documented signal format.
    After: return ``<path>::<topic>::<source_ticket>``.
    """
    topic, source_ticket = key
    return f"{relative_path}::{topic}::{source_ticket}"


def _compare_archives(worktree_a: Path, worktree_b: Path) -> Result:
    """Compare all archive keys and all repeated records for each key.

    Before: both worktree roots are existing directories.
    During: load each archive, compare sorted fingerprint lists per key, and
            count distinct keys in each filename union.
    After: return record divergence signals and the distinct-key scan count.
    """
    divergent: list[str] = []
    only_in_a: list[str] = []
    only_in_b: list[str] = []
    scanned = 0

    files_a = _relative_files(worktree_a, ARCHIVE_GLOB)
    files_b = _relative_files(worktree_b, ARCHIVE_GLOB)
    for relative_path in sorted(set(files_a) | set(files_b)):
        records_a = (
            _load_archive_records(files_a[relative_path])
            if relative_path in files_a
            else {}
        )
        records_b = (
            _load_archive_records(files_b[relative_path])
            if relative_path in files_b
            else {}
        )
        all_keys = sorted(set(records_a) | set(records_b), key=repr)
        scanned += len(all_keys)
        for key in all_keys:
            signal = _record_signal(relative_path, key)
            in_a = key in records_a
            in_b = key in records_b
            if in_a and not in_b:
                only_in_a.append(signal)
            elif in_b and not in_a:
                only_in_b.append(signal)
            elif sorted(records_a[key]) != sorted(records_b[key]):
                divergent.append(signal)

    return {
        "divergent_records": sorted(divergent),
        "only_in_a_records": sorted(only_in_a),
        "only_in_b_records": sorted(only_in_b),
        "scanned_records": scanned,
    }


def _sha256_of(path: Path) -> str:
    """Hash one prompt's exact bytes.

    Before: ``path`` names a prompt file.
    During: read its bytes and calculate SHA-256 without newline normalization.
    After: return the hexadecimal digest, or raise a path-bearing ``ValueError``.
    """
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{path}: no se puede leer: {exc}") from exc
    return hashlib.sha256(content).hexdigest()


def _compare_prompts(worktree_a: Path, worktree_b: Path) -> Result:
    """Compare prompt files by exact-byte SHA-256.

    Before: both worktree roots are existing directories.
    During: enumerate the union of prompt paths and hash every present file.
    After: return file divergence signals and the number of scanned files.
    """
    divergent: list[str] = []
    only_in_a: list[str] = []
    only_in_b: list[str] = []

    files_a = _relative_files(worktree_a, PROMPTS_GLOB)
    files_b = _relative_files(worktree_b, PROMPTS_GLOB)
    all_relative_paths = sorted(set(files_a) | set(files_b))
    hashes_a = {relative: _sha256_of(path) for relative, path in files_a.items()}
    hashes_b = {relative: _sha256_of(path) for relative, path in files_b.items()}

    for relative_path in all_relative_paths:
        in_a = relative_path in files_a
        in_b = relative_path in files_b
        if in_a and not in_b:
            only_in_a.append(relative_path)
        elif in_b and not in_a:
            only_in_b.append(relative_path)
        elif hashes_a[relative_path] != hashes_b[relative_path]:
            divergent.append(relative_path)

    return {
        "divergent_files": sorted(divergent),
        "only_in_a": sorted(only_in_a),
        "only_in_b": sorted(only_in_b),
        "scanned_files": len(all_relative_paths),
    }


def compare_worktrees(worktree_a: Path, worktree_b: Path) -> Result:
    """Compare the two read-only worktree surfaces.

    Before: ``worktree_a`` and ``worktree_b`` identify the roots to inspect.
    During: compare memory archives per record and prompts per exact file bytes.
    After: return the nine documented result fields, including ``scanned``.
    """
    archives = _compare_archives(worktree_a, worktree_b)
    prompts = _compare_prompts(worktree_a, worktree_b)
    return {
        **archives,
        **prompts,
        "scanned": archives["scanned_records"] + prompts["scanned_files"],
    }


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser.

    Before: no parser state is required.
    During: declare the two worktree roots and optional JSON output.
    After: return an argparse parser explaining that prompt bytes are exact.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Compare memory archives per record and prompts per exact bytes; "
            "line-ending changes in prompts count as divergence."
        )
    )
    parser.add_argument(
        "--worktree-a", required=True, type=Path, help="First worktree root."
    )
    parser.add_argument(
        "--worktree-b", required=True, type=Path, help="Second worktree root."
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON."
    )
    return parser


def _has_divergence(result: Result) -> bool:
    """Return whether any comparison signal is present.

    Before: ``result`` is a comparison result with all signal lists.
    During: inspect each divergence or one-sided presence list.
    After: return ``True`` only when the result diverges.
    """
    return any(
        result[key]
        for key in (
            "divergent_records",
            "only_in_a_records",
            "only_in_b_records",
            "divergent_files",
            "only_in_a",
            "only_in_b",
        )
    )


def _safe_for_stream(message: str, stream: TextIO) -> str:
    """Escape output characters unsupported by a stream encoding.

    Before: ``message`` is text and ``stream`` exposes an optional encoding.
    During: encode with ``backslashreplace`` and decode back to stream text.
    After: return text that can be printed without a console encoding error.
    """
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        return message.encode(encoding, errors="backslashreplace").decode(encoding)
    except (LookupError, UnicodeError):
        return message.encode("utf-8", errors="backslashreplace").decode("utf-8")


def _emit(message: str, stream: TextIO | None = None) -> None:
    """Print one safely encoded line.

    Before: ``message`` is the complete line and ``stream`` may be omitted.
    During: select the current standard stream and escape unsupported text.
    After: write exactly one line to that stream.
    """
    target = sys.stdout if stream is None else stream
    print(_safe_for_stream(message, target), file=target)


def _print_section(label: str, entries: list[str]) -> None:
    """Print a human report section when it has entries.

    Before: ``label`` identifies a report section and ``entries`` are signals.
    During: emit the heading and one indented signal per entry when non-empty.
    After: no output is produced for an empty section.
    """
    if entries:
        _emit(f"[check-worktree-divergence] {label}:")
        for entry in entries:
            _emit(f"  - {entry}")


def _print_human_report(result: Result, worktree_a: Path, worktree_b: Path) -> None:
    """Print the non-JSON comparison report.

    Before: ``result`` is complete and both worktree paths are resolved.
    During: print scan totals, non-empty divergence sections, and clean status.
    After: emit the documented human-readable report only to stdout.
    """
    _emit(
        f"[check-worktree-divergence] escaneados {result['scanned_records']} "
        f"records + {result['scanned_files']} prompts"
    )
    _print_section(
        "RECORDS DIVERGENTES (mismo topic+source_ticket)",
        result["divergent_records"],
    )
    _print_section(f"records solo en {worktree_a}", result["only_in_a_records"])
    _print_section(f"records solo en {worktree_b}", result["only_in_b_records"])
    _print_section("PROMPTS CON CONTENIDO DIVERGENTE", result["divergent_files"])
    _print_section(f"prompts solo en {worktree_a}", result["only_in_a"])
    _print_section(f"prompts solo en {worktree_b}", result["only_in_b"])
    if not _has_divergence(result):
        _emit("[check-worktree-divergence] OK: sin divergencia detectada")


def main(argv: list[str] | None = None) -> int:
    """Run the detector and return its documented exit code.

    Before: ``argv`` is optional CLI input for two worktree roots and a format.
    During: validate roots, compare read-only surfaces, and report errors on
            stderr without emitting partial JSON.
    After: return 0 clean, 1 divergent, or 2 for usage/data/empty-surface error.
    """
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    try:
        worktree_a = args.worktree_a.resolve()
        worktree_b = args.worktree_b.resolve()
    except (OSError, RuntimeError) as exc:
        _emit(f"[check-worktree-divergence] ERROR: {exc}", sys.stderr)
        return 2

    for label, worktree in (("--worktree-a", worktree_a), ("--worktree-b", worktree_b)):
        try:
            is_dir = worktree.is_dir()
        except OSError as exc:
            _emit(f"[check-worktree-divergence] ERROR: {worktree}: {exc}", sys.stderr)
            return 2
        if not is_dir:
            _emit(
                f"[check-worktree-divergence] ERROR: {label} no es un directorio: "
                f"{worktree}",
                sys.stderr,
            )
            return 2

    try:
        result = compare_worktrees(worktree_a, worktree_b)
    except (ValueError, OSError) as exc:
        _emit(f"[check-worktree-divergence] ERROR: {exc}", sys.stderr)
        return 2

    if result["scanned_records"] == 0 and result["scanned_files"] == 0:
        _emit(
            "[check-worktree-divergence] ERROR: nada que comparar en "
            f"{worktree_a} y {worktree_b}",
            sys.stderr,
        )
        return 2

    if args.json:
        _emit(json.dumps(result, indent=2))
    else:
        _print_human_report(result, worktree_a, worktree_b)
    return 1 if _has_divergence(result) else 0


if __name__ == "__main__":
    sys.exit(main())
