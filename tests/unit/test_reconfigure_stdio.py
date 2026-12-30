"""WOT-2026-252f: reconfiguring a standard stream must not leave it in strict mode.

``TextIOWrapper.reconfigure(encoding=...)`` without ``errors`` resets the error
handler to ``strict``. Inside pytest that stream is the capture buffer: one byte
that is not UTF-8 then breaks every later test of the same process.
"""

from __future__ import annotations

import ast
import io
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import memory_context


ROOT = Path(__file__).resolve().parents[2]


def _strict_reconfigures(source: str) -> list[int]:
    """Before: ``source`` is Python code.
    During: visit every ``reconfigure(...)`` call that sets the encoding.
    After: return the lines that leave the stream strict.
    """
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        values = {item.arg: item.value for item in node.keywords}
        if name != "reconfigure" or "encoding" not in values:
            continue
        errors = values.get("errors")
        if errors is None or (
            isinstance(errors, ast.Constant) and errors.value in (None, "strict")
        ):
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('s.reconfigure(encoding="utf-8")', [1]),
        ('reconfigure(encoding="utf-8", errors="strict")', [1]),
        ('s.reconfigure(encoding="utf-8", errors=None)', [1]),
        ('s.reconfigure(encoding="utf-8", errors="replace")', []),
        ("s.reconfigure(line_buffering=True)", []),
    ],
)
def test_252f_the_scan_tells_strict_from_tolerant(
    source: str, expected: list[int]
) -> None:
    """Before: one call of each shape. During: scan it. After: only strict ones."""
    assert _strict_reconfigures(source) == expected


def test_252f_no_program_leaves_a_standard_stream_strict() -> None:
    """Before: the tracked programs of the engine, without its tests.
    During: scan those that mention ``reconfigure``.
    After: none sets the encoding without a tolerant error handler.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py", ":!tests"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    scanned, strict = 0, []
    for name in filter(None, listed.split("\0")):
        path = ROOT / name
        if not path.is_file():
            continue
        source = path.read_text(encoding="utf-8-sig")
        if "reconfigure" not in source:
            continue
        scanned += 1
        strict += [f"{name}:{line}" for line in _strict_reconfigures(source)]
    assert scanned
    assert strict == []


def test_252f_memory_context_keeps_reading_a_foreign_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: stdout is a tolerant buffer holding a byte that is not UTF-8.
    During: memory_context prepares stdout, as it does when a test calls it.
    After: the buffer is UTF-8 and is still readable.
    """
    stream = io.TextIOWrapper(
        io.BytesIO(b"n\xa3mero"), encoding="latin-1", errors="replace"
    )
    monkeypatch.setattr(sys, "stdout", stream)
    memory_context._ensure_utf8_stdout()
    assert stream.encoding == "utf-8"
    assert stream.read() == "n\ufffdmero"
