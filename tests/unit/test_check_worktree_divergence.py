"""Hermetic tests for the worktree divergence detector."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import check_worktree_divergence as detector


def _seed_archive(worktree: Path, name: str, records: list[dict]) -> None:
    """Write JSONL records into one isolated worktree."""
    archive_dir = worktree / ".agent" / "runtime" / "memory" / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    content = "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in records
    )
    (archive_dir / name).write_text(content, encoding="utf-8")


def _seed_archive_bytes(worktree: Path, name: str, content: bytes) -> None:
    """Write exact JSONL bytes into one isolated worktree."""
    archive_dir = worktree / ".agent" / "runtime" / "memory" / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / name).write_bytes(content)


def _seed_prompt(worktree: Path, name: str, content: str) -> None:
    """Write one UTF-8 prompt into an isolated worktree."""
    prompt = worktree / "prompts" / name
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text(content, encoding="utf-8")


def _seed_prompt_bytes(worktree: Path, name: str, content: bytes) -> None:
    """Write exact prompt bytes into an isolated worktree."""
    prompt = worktree / "prompts" / name
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_bytes(content)


def _signal(name: str, topic: object, source_ticket: object) -> str:
    """Build the documented archive signal used by exact assertions."""
    return f".agent/runtime/memory/archive/{name}::{topic}::{source_ticket}"


def _make_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Create two empty isolated worktree roots."""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    return a, b


def _snapshot(root: Path) -> dict[str, bytes]:
    """Capture all paths and file bytes below an isolated root."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_a01_record_only_in_b(tmp_path: Path) -> None:
    """Report a key that exists only in B."""
    a, b = _make_pair(tmp_path)
    shared = {"topic": "x", "source_ticket": "T-1", "signal": "same"}
    extra = {"topic": "y", "source_ticket": "T-2", "signal": "extra"}
    _seed_archive(a, "observations.2026-07.jsonl", [shared])
    _seed_archive(b, "observations.2026-07.jsonl", [shared, extra])

    result = detector.compare_worktrees(a, b)
    assert result["only_in_b_records"] == [
        _signal("observations.2026-07.jsonl", "y", "T-2")
    ]
    assert result["only_in_a_records"] == []
    assert result["divergent_records"] == []
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 1


def test_a02_prompt_same_lines_different_content(tmp_path: Path) -> None:
    """Detect prompt content changes with an unchanged line count."""
    a, b = _make_pair(tmp_path)
    name = "same_lines.md"
    _seed_prompt(a, name, "one\nold\nthree\n")
    _seed_prompt(b, name, "one\nnew\nthree\n")

    result = detector.compare_worktrees(a, b)
    assert result["divergent_files"] == [f"prompts/{name}"]
    assert result["scanned_files"] == 1
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 1


def test_a03_prompt_divergence_and_only_in_b(tmp_path: Path) -> None:
    """Report one changed prompt and one prompt present only in B."""
    a, b = _make_pair(tmp_path)
    _seed_archive(
        a, "observations.2026-07.jsonl", [{"topic": "x", "source_ticket": "T"}]
    )
    _seed_archive(
        b, "observations.2026-07.jsonl", [{"topic": "x", "source_ticket": "T"}]
    )
    _seed_prompt(a, "changed.md", "A\n")
    _seed_prompt(b, "changed.md", "B\n")
    _seed_prompt(b, "only_b.md", "B only\n")

    result = detector.compare_worktrees(a, b)
    assert result["divergent_files"] == ["prompts/changed.md"]
    assert result["only_in_b"] == ["prompts/only_b.md"]
    assert result["only_in_a"] == []
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 1


def test_only_in_a_record_and_prompt(tmp_path: Path) -> None:
    """Report one archive record and one prompt present only in A."""
    a, b = _make_pair(tmp_path)
    shared = {"topic": "x", "source_ticket": "T", "signal": "same"}
    extra = {"topic": "y", "source_ticket": "T2", "signal": "only a"}
    _seed_archive(a, "observations.2026-07.jsonl", [shared, extra])
    _seed_archive(b, "observations.2026-07.jsonl", [shared])
    _seed_prompt(a, "common.md", "same\n")
    _seed_prompt(a, "only_a.md", "only a\n")
    _seed_prompt(b, "common.md", "same\n")

    result = detector.compare_worktrees(a, b)
    assert result["only_in_a_records"] == [
        _signal("observations.2026-07.jsonl", "y", "T2")
    ]
    assert result["only_in_a"] == ["prompts/only_a.md"]
    assert result["only_in_b_records"] == []
    assert result["only_in_b"] == []
    assert result["divergent_records"] == []
    assert result["divergent_files"] == []
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 1


def test_a04_same_key_different_signal(tmp_path: Path) -> None:
    """Report a changed fingerprint for one shared key."""
    a, b = _make_pair(tmp_path)
    _seed_archive(
        a,
        "observations.2026-07.jsonl",
        [{"topic": "x", "source_ticket": "T", "signal": "A"}],
    )
    _seed_archive(
        b,
        "observations.2026-07.jsonl",
        [{"topic": "x", "source_ticket": "T", "signal": "B"}],
    )

    result = detector.compare_worktrees(a, b)
    assert result["divergent_records"] == [
        _signal("observations.2026-07.jsonl", "x", "T")
    ]
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 1


def test_a05_invalid_line_reports_file_and_line(tmp_path: Path) -> None:
    """Reject a malformed second JSONL line with its exact location."""
    a, b = _make_pair(tmp_path)
    _seed_archive_bytes(a, "observations.2026-07.jsonl", b'{"topic":"x"}\n{bad\n')
    _seed_archive(b, "observations.2026-07.jsonl", [])

    with pytest.raises(ValueError, match=r"observations\.2026-07\.jsonl:2"):
        detector.compare_worktrees(a, b)
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 2


def test_d01_mutation_round_trip(tmp_path: Path) -> None:
    """Detect insertion and then confirm clean state after removal."""
    a, b = _make_pair(tmp_path)
    record = {"topic": "x", "source_ticket": "T", "signal": "same"}
    _seed_archive(a, "observations.2026-07.jsonl", [record])
    _seed_archive(b, "observations.2026-07.jsonl", [record])
    args = ["--worktree-a", str(a), "--worktree-b", str(b)]
    assert detector.main(args) == 0
    _seed_archive(
        b, "observations.2026-07.jsonl", [record, {"topic": "y", "source_ticket": "T2"}]
    )
    assert detector.main(args) == 1
    result = detector.compare_worktrees(a, b)
    assert result["only_in_b_records"] == [
        _signal("observations.2026-07.jsonl", "y", "T2")
    ]
    _seed_archive(b, "observations.2026-07.jsonl", [record])
    assert detector.main(args) == 0


def test_d02_cli_outputs_and_errors(tmp_path: Path, capsys) -> None:
    """Validate human, JSON, missing-path, and corrupt-input CLI output."""
    a, b = _make_pair(tmp_path)
    _seed_prompt(a, "only_a.md", "x\n")
    _seed_prompt(b, "only_a.md", "x\n")
    args = ["--worktree-a", str(a), "--worktree-b", str(b)]
    assert detector.main(args) == 0
    clean_lines = capsys.readouterr().out.splitlines()
    assert clean_lines == [
        "[check-worktree-divergence] escaneados 0 records + 1 prompts",
        "[check-worktree-divergence] OK: sin divergencia detectada",
    ]
    _seed_prompt(b, "only_a.md", "changed\n")
    assert detector.main(args) == 1
    assert "OK:" not in capsys.readouterr().out
    assert (
        detector.main(
            ["--worktree-a", str(a), "--worktree-b", str(tmp_path / "missing")]
        )
        == 2
    )
    assert "missing" in capsys.readouterr().err
    _seed_archive_bytes(a, "observations.2026-07.jsonl", b"{bad\n")
    assert detector.main(args) == 2
    assert "observations.2026-07.jsonl:1" in capsys.readouterr().err

    _seed_archive_bytes(a, "observations.2026-07.jsonl", b'{"topic":"x"}\n')
    _seed_archive_bytes(b, "observations.2026-07.jsonl", b'{"topic":"x"}\n')
    clean_json_args = [*args, "--json"]
    assert detector.main(clean_json_args) == 1
    parsed = json.loads(capsys.readouterr().out)
    assert set(parsed) == {
        "divergent_records",
        "only_in_a_records",
        "only_in_b_records",
        "scanned_records",
        "divergent_files",
        "only_in_a",
        "only_in_b",
        "scanned_files",
        "scanned",
    }
    assert parsed["divergent_files"] == ["prompts/only_a.md"]
    _seed_prompt(b, "only_a.md", "x\n")
    assert detector.main(clean_json_args) == 0
    assert set(json.loads(capsys.readouterr().out)) == set(parsed)
    _seed_archive_bytes(a, "observations.2026-07.jsonl", b"3\n")
    assert detector.main(clean_json_args) == 2
    assert capsys.readouterr().out == ""


def test_r3_unreadable_prompt_fails_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    """Return rc 2 and the prompt path when a prompt cannot be read."""
    a, b = _make_pair(tmp_path)
    _seed_prompt(a, "unreadable.md", "A\n")
    _seed_prompt(b, "unreadable.md", "B\n")
    original_read_bytes = Path.read_bytes

    def unreadable(path: Path) -> bytes:
        if path.name == "unreadable.md":
            raise PermissionError("denied")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 2
    assert "unreadable.md" in capsys.readouterr().err


def test_r8_json_cp1252_remains_parseable(tmp_path: Path, monkeypatch) -> None:
    """Keep JSON valid on cp1252 output with an escaped non-BMP topic."""
    a, b = _make_pair(tmp_path)
    archive_name = "observations.2026-07.jsonl"
    _seed_archive(a, archive_name, [])
    _seed_archive(
        b,
        archive_name,
        [{"topic": "\U0001f600", "source_ticket": "T"}],
    )
    stream_bytes = io.BytesIO()
    stream = io.TextIOWrapper(stream_bytes, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)

    rc = detector.main(["--worktree-a", str(a), "--worktree-b", str(b), "--json"])
    stream.flush()
    parsed = json.loads(stream_bytes.getvalue().decode("cp1252"))

    assert rc == 1
    assert parsed["only_in_b_records"] == [_signal(archive_name, "\U0001f600", "T")]


def test_r3_glob_oserror_fails_closed(tmp_path: Path, monkeypatch, capsys) -> None:
    """Return rc 2 when glob raises while its generator is iterated."""
    a, b = _make_pair(tmp_path)
    original_glob = Path.glob

    def failing_glob(path: Path, pattern: str) -> object:
        if path == a:

            def broken() -> object:
                raise PermissionError("denied")
                yield path

            return broken()
        return original_glob(path, pattern)

    monkeypatch.setattr(Path, "glob", failing_glob)

    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 2
    assert str(a) in capsys.readouterr().err


def test_r2_repeated_key_changed_first_record(tmp_path: Path) -> None:
    """Compare every repeated record and flag a changed first occurrence."""
    a, b = _make_pair(tmp_path)
    first_a = {"topic": "x", "source_ticket": "T", "signal": "first-a"}
    first_b = {"topic": "x", "source_ticket": "T", "signal": "first-b"}
    second = {"topic": "x", "source_ticket": "T", "signal": "second"}
    _seed_archive(a, "observations.2026-07.jsonl", [first_a, second])
    _seed_archive(b, "observations.2026-07.jsonl", [first_b, second])

    result = detector.compare_worktrees(a, b)
    assert result["divergent_records"] == [
        _signal("observations.2026-07.jsonl", "x", "T")
    ]
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 1


def test_r2_repeated_key_order_is_irrelevant(tmp_path: Path) -> None:
    """Treat the same repeated fingerprints in reverse order as equal."""
    a, b = _make_pair(tmp_path)
    first = {"topic": "x", "source_ticket": "T", "signal": "first"}
    second = {"topic": "x", "source_ticket": "T", "signal": "second"}
    _seed_archive(a, "observations.2026-07.jsonl", [first, second])
    _seed_archive(b, "observations.2026-07.jsonl", [second, first])

    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 0


def test_r2_repeated_record_count_is_compared(tmp_path: Path) -> None:
    """Treat a duplicate count change as divergence."""
    a, b = _make_pair(tmp_path)
    record = {"topic": "x", "source_ticket": "T", "signal": "same"}
    _seed_archive(a, "observations.2026-07.jsonl", [record, record])
    _seed_archive(b, "observations.2026-07.jsonl", [record])

    result = detector.compare_worktrees(a, b)
    assert result["divergent_records"] == [
        _signal("observations.2026-07.jsonl", "x", "T")
    ]


@pytest.mark.parametrize("case", ["scalar", "utf8", "topic_list", "unreadable"])
def test_r3_invalid_archive_inputs_fail_closed(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Reject scalar, invalid UTF-8, unusable key, and unreadable input."""
    a, b = _make_pair(tmp_path)
    archive_name = "observations.2026-07.jsonl"
    if case == "scalar":
        content = b"3\n"
    elif case == "utf8":
        content = b"\xff\n"
    elif case == "topic_list":
        content = b'{"topic": [], "source_ticket": "T"}\n'
    else:
        content = b'{"topic": "x", "source_ticket": "T"}\n'
        original_read_bytes = Path.read_bytes

        def unreadable(path: Path) -> bytes:
            if path.name == archive_name:
                raise PermissionError("denied")
            return original_read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", unreadable)
    _seed_archive_bytes(a, archive_name, content)
    _seed_archive(b, archive_name, [])

    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 2
    error = capsys.readouterr().err
    assert archive_name in error
    if case != "unreadable":
        assert f"{archive_name}:1" in error


def test_r3_mixed_key_types_sort_without_type_error(tmp_path: Path) -> None:
    """Allow null and numeric key parts beside text keys."""
    a, b = _make_pair(tmp_path)
    records = [
        {"topic": None, "source_ticket": 7, "signal": "null"},
        {"topic": "text", "source_ticket": "T", "signal": "text"},
    ]
    _seed_archive(a, "observations.2026-07.jsonl", records)
    _seed_archive(b, "observations.2026-07.jsonl", records)

    result = detector.compare_worktrees(a, b)
    assert result["divergent_records"] == []
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 0


def test_r4_empty_roots_are_an_error(tmp_path: Path, capsys) -> None:
    """Reject two roots with no comparison material in both output modes."""
    a, b = _make_pair(tmp_path)
    args = ["--worktree-a", str(a), "--worktree-b", str(b)]
    assert detector.main(args) == 2
    captured = capsys.readouterr()
    assert "nada que comparar" in captured.err
    assert str(a) in captured.err and str(b) in captured.err
    assert captured.out == ""
    assert detector.main([*args, "--json"]) == 2
    captured = capsys.readouterr()
    assert "nada que comparar" in captured.err
    assert captured.out == ""


def test_r5_u2028_is_not_a_line_split(tmp_path: Path) -> None:
    """Keep U+2028 inside a JSON string when splitting archive bytes."""
    a, b = _make_pair(tmp_path)
    record = {"topic": "x", "source_ticket": "T", "signal": "one\u2028two"}
    _seed_archive(a, "observations.2026-07.jsonl", [record])
    _seed_archive(b, "observations.2026-07.jsonl", [record])

    result = detector.compare_worktrees(a, b)
    assert result["scanned_records"] == 1
    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 0


def test_r5_console_encoding_is_safe(tmp_path: Path, monkeypatch) -> None:
    """Escape a topic outside cp1252 instead of raising while reporting."""
    a, b = _make_pair(tmp_path)
    _seed_archive(
        a, "observations.2026-07.jsonl", [{"topic": "plain", "source_ticket": "T"}]
    )
    _seed_archive(
        b, "observations.2026-07.jsonl", [{"topic": "\u4e2d", "source_ticket": "T"}]
    )
    stream_bytes = io.BytesIO()
    stream = io.TextIOWrapper(stream_bytes, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)

    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 1
    stream.flush()


def test_r6_id_and_json_key_order_do_not_change_fingerprint(tmp_path: Path) -> None:
    """Ignore an id-only and JSON object ordering change via fingerprint."""
    a, b = _make_pair(tmp_path)
    record_a = {"id": "a", "topic": "x", "source_ticket": "T", "signal": "same"}
    record_b = {"signal": "same", "source_ticket": "T", "topic": "x", "id": "b"}
    _seed_archive(a, "observations.2026-07.jsonl", [record_a])
    _seed_archive(b, "observations.2026-07.jsonl", [record_b])

    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 0


def test_r7_line_endings_are_exact_prompt_bytes(tmp_path: Path) -> None:
    """Report LF versus CRLF as prompt divergence."""
    a, b = _make_pair(tmp_path)
    _seed_prompt_bytes(a, "line_endings.md", b"one\ntwo\n")
    _seed_prompt_bytes(b, "line_endings.md", b"one\r\ntwo\r\n")

    result = detector.compare_worktrees(a, b)
    assert result["divergent_files"] == ["prompts/line_endings.md"]


def test_r1_main_does_not_mutate_paths_or_bytes(tmp_path: Path) -> None:
    """Prove that the detector leaves both input trees byte-identical."""
    a, b = _make_pair(tmp_path)
    record = {"topic": "x", "source_ticket": "T", "signal": "same"}
    _seed_archive(a, "observations.2026-07.jsonl", [record])
    _seed_archive(b, "observations.2026-07.jsonl", [record])
    _seed_prompt(a, "same.md", "same\n")
    _seed_prompt(b, "same.md", "same\n")
    before = (_snapshot(a), _snapshot(b))

    assert detector.main(["--worktree-a", str(a), "--worktree-b", str(b)]) == 0
    assert before == (_snapshot(a), _snapshot(b))
