#!/usr/bin/env python3
"""Build the deterministic four-section package used by exploratory lenses.

The package is deliberately mechanical: it validates the four required inputs,
keeps small content inline, and represents larger content by the file that
already contains it.  Exploratory loop rounds are also emitted without the
government-only nonce and phase options.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from pathlib import Path


MAX_INLINE_BYTES = 15_000
SECTION_NAMES = ("cambio", "ficha", "matriz", "extractos")


def _read_section_file(path: Path, name: str) -> str:
    """Read one section file with a useful, fail-closed error.

    Before: ``path`` identifies the caller-provided source for ``name``.
    During: read UTF-8 text without changing its bytes semantically.
    After: return the text, or raise ``ValueError`` naming the bad section.
    """
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"fichero invalido para {name}: {path}") from exc


def generate_package(
    sections: Mapping[str, str],
    *,
    section_files: Mapping[str, str | Path] | None = None,
) -> str:
    """Render the four-section package in a stable order.

    Before: ``sections`` contains the four named payloads and ``section_files``
    optionally maps oversized payloads to their existing UTF-8 files.
    During: validate names, measure UTF-8 bytes, and render each section either
    inline or as a deterministic ``file:`` reference.
    After: return the package text; missing sections and oversized inline
    payloads raise ``ValueError`` before any output is produced.
    """
    missing = [name for name in SECTION_NAMES if name not in sections]
    unknown = sorted(set(sections) - set(SECTION_NAMES))
    if missing:
        raise ValueError(f"faltan secciones: {', '.join(missing)}")
    if unknown:
        raise ValueError(f"secciones desconocidas: {', '.join(unknown)}")

    files = section_files or {}
    rendered: list[str] = []
    for name in SECTION_NAMES:
        content = str(sections[name])
        if len(content.encode("utf-8")) <= MAX_INLINE_BYTES:
            rendered.extend((f"## {name}", content, ""))
            continue
        raw_path = files.get(name)
        if raw_path is None:
            raise ValueError(f"{name} supera {MAX_INLINE_BYTES} bytes y exige fichero")
        path = Path(raw_path)
        source = _read_section_file(path, name)
        if source != content:
            raise ValueError(f"contenido de {name} no coincide con su fichero")
        rendered.extend((f"## {name}", f"file: {path}", ""))
    return "\n".join(rendered).rstrip() + "\n"


def build_exploration_command(content_file: str | Path, ticket: str) -> str:
    """Build the IM loop-round command for an exploratory package.

    Before: ``content_file`` is the package payload and ``ticket`` is its ID.
    During: compose only the common loop-round arguments and exploratory type.
    After: return a command containing neither government nonce nor phase flags.
    """
    for field, value in (("content_file", content_file), ("ticket", ticket)):
        raw = str(value)
        if (
            not raw
            or any(character.isspace() for character in raw)
            or raw.startswith("-")
        ):
            raise ValueError(f"{field} invalido: {raw!r}")
    return (
        "python scripts/ensemble_dispatch.py loop-round"
        f" --content-file {Path(content_file)}"
        f" --ticket {ticket} --task-type exploracion"
    )


def _parse_args() -> argparse.Namespace:
    """Parse the small CLI surface for package generation.

    Before: command-line arguments may provide inline values or source files.
    During: configure one destination and four named section inputs.
    After: return parsed arguments; argparse handles syntax errors.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    for name in SECTION_NAMES:
        parser.add_argument(f"--{name}")
        parser.add_argument(f"--{name}-file", type=Path)
    return parser.parse_args()


def main() -> int:
    """Generate a package from CLI inputs.

    Before: parsed arguments identify exactly four sections and an output path.
    During: load file-backed inputs, validate and render the package.
    After: write the destination and return zero, or print an error and return 2.
    """
    args = _parse_args()
    sections: dict[str, str] = {}
    files: dict[str, Path] = {}
    try:
        for name in SECTION_NAMES:
            inline = getattr(args, name)
            file_path = getattr(args, f"{name}_file")
            if inline is None and file_path is None:
                raise ValueError(f"falta entrada para {name}")
            if file_path is not None:
                sections[name] = _read_section_file(file_path, name)
                files[name] = file_path
            else:
                sections[name] = inline
        args.output.write_text(
            generate_package(sections, section_files=files), encoding="utf-8"
        )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
