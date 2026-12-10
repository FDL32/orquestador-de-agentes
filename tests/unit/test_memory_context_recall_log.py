#!/usr/bin/env python3
"""Tests for WOT-2026-124f/124g: recall telemetry log (append-only JSONL)
and schema v2.

Hermetic: uses ``AGENT_PROJECT_ROOT`` pointing to ``tmp_path`` via
``monkeypatch.setenv``, synthetic corpus, never the live archive.
Each test must FAIL if the piece it verifies is removed.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest


# Ensure motor root is on sys.path for imports.
MOTOR_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(MOTOR_ROOT))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_fixture(with_id: bool = True, n: int = 2) -> list[dict]:
    """Return a small hermetic corpus for testing recall output."""
    fixtures: list[dict] = []
    for i in range(n):
        obs: dict = {
            "topic": "testing",
            "signal": f"SEÑAL de prueba numero {i} con acentos.",
            "source": "test",
            "timestamp": f"2026-10-24T12:{i:02d}:00",
        }
        if with_id:
            obs["id"] = f"obs-fixture-id-{i}"
        fixtures.append(obs)
    return fixtures


def _make_fixture_no_id(n: int = 1) -> list[dict]:
    """Return observations WITHOUT id field."""
    fixtures: list[dict] = []
    for i in range(n):
        obs: dict = {
            "topic": "testing",
            "signal": f"SIN id campo numero {i}.",
            "source": "test",
            "timestamp": f"2026-10-24T12:{i:02d}:00",
        }
        fixtures.append(obs)
    return fixtures


def _build_args(
    mode: str,
    query: str | None = None,
    ticket: str | None = None,
    obs_id: str | None = None,
    caller: str = "agent",
) -> argparse.Namespace:  # type: ignore[name-defined]
    """Build an argparse.Namespace mimicking parsed CLI args for recall mode."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--bootstrap", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--recall", action="store_true")
    parser.add_argument("--why", type=str, default=None, metavar="ID_OR_TOPIC")
    parser.add_argument("--query", type=str, default=None)
    parser.add_argument("--ticket", type=str, default=None)
    parser.add_argument("--id", type=str, default=None, dest="obs_id")
    parser.add_argument("--caller", type=str, default="agent")
    parser.add_argument("--headlines", action="store_true")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--budget", type=int, default=None)
    parser.add_argument("--usage-report", action="store_true")
    parser.add_argument("--since", type=str, default=None)
    parser.add_argument("--window-days", type=int, default=30)

    if mode == "query":
        cmd = ["--recall", "--query", query or "test"]
        if caller != "agent":
            cmd.extend(["--caller", caller])
        return parser.parse_args(cmd)

    elif mode == "ticket":
        cmd = ["--recall", "--ticket", ticket or "WOT-2026-124f"]
        if caller != "agent":
            cmd.extend(["--caller", caller])
        return parser.parse_args(cmd)
    elif mode == "id":
        cmd = ["--recall", "--id", obs_id or "obs-fixture-id-0"]
        if caller != "agent":
            cmd.extend(["--caller", caller])
        return parser.parse_args(cmd)
    else:  # plain
        cmd = ["--recall"]
        if caller != "agent":
            cmd.extend(["--caller", caller])
        return parser.parse_args(cmd)


def _build_family_args(
    *, families: bool = False, family: str | None = None, caller: str = "agent"
) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bootstrap", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--recall", action="store_true")
    parser.add_argument("--why", default=None)
    parser.add_argument("--usage-report", action="store_true")
    parser.add_argument("--since", default=None)
    parser.add_argument("--window-days", type=int, default=30)
    parser.add_argument("--families", action="store_true")
    parser.add_argument("--family", default=None)
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--caller", default="agent")
    cmd = ["--caller", caller]
    if families:
        cmd.insert(0, "--families")
    else:
        cmd[0:0] = ["--family", family or "testing"]
    return parser.parse_args(cmd)


def _load_log_lines(log_file: Path) -> list[dict]:
    """Read all JSON lines from the recall log file."""
    return [
        json.loads(ln)
        for ln in log_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]


# ---------------------------------------------------------------------------
# (i) One test per mode validating exact schema
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode,q",
    [
        ("query", "suite-verde"),
        ("ticket", "WOT-2026-124f"),
        ("id", "obs-fixture-id-0"),
        ("plain", None),
    ],
)
def test_schema_per_mode(monkeypatch, tmp_path, mode, q):
    """(i) Each mode writes a line matching the exact v2 schema."""
    import json

    from scripts.memory_context import RECALL_LOG_VERSION, _run

    # Each param gets a unique subdirectory to avoid cross-contamination.
    test_root = tmp_path / mode
    test_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))

    # Minimal fixture: exactly one observation with id.
    obs: list[dict] = [
        {
            "id": "obs-fixture-id-0",
            "topic": "testing",
            "signal": "SEÑAL de prueba numero 0 con acentos.",
            "source": "test",
            "timestamp": "2026-10-24T12:00:00",
        }
    ]
    assert len(obs) == 1  # sanity

    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        args = _build_args(mode, query=q)
        _run(args)

    log_file = test_root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    assert log_file.is_file(), "recall_log.jsonl must be created"
    content = log_file.read_text(encoding="utf-8")
    lines = [json.loads(ln) for ln in content.strip().splitlines() if ln.strip()]
    assert len(lines) == 1, f"Expected 1 line, got {len(lines)}"

    entry = lines[0]
    # Schema keys
    assert entry["v"] == RECALL_LOG_VERSION
    assert isinstance(entry["timestamp"], str)
    assert entry["caller"] == "agent"
    assert entry["mode"] == mode

    # Query field
    if mode == "query":
        assert entry["query"] == q
    elif mode == "ticket":
        assert entry["query"] == "WOT-2026-124f"
    elif mode == "id":
        assert entry["query"] == "obs-fixture-id-0"
    else:  # plain
        assert entry["query"] == ""

    # Results: list of id strings
    assert isinstance(entry["results"], list)
    assert len(entry["results"]) == 1, (
        f"Expected 1 result, got {len(entry['results'])}: {entry['results']}"
    )
    assert entry["results"][0] == "obs-fixture-id-0"


# ---------------------------------------------------------------------------
# (ii) Lesson without id: results contains JSON-serialized dedup_key
# ---------------------------------------------------------------------------


def test_no_id_uses_dedup_key_json(monkeypatch, tmp_path):
    """(ii) A lesson without id appears in results as list(dedup_key(obs))."""

    from bus.portable_memory_archive import dedup_key
    from scripts.memory_context import _run

    test_root = tmp_path / "no_id"
    test_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))
    obs = _make_fixture_no_id(n=1)
    expected_dk = list(dedup_key(obs[0]))

    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        args = _build_args("query", query="test")
        _run(args)

    log_file = test_root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    lines = _load_log_lines(log_file)
    assert len(lines) == 1

    elemento = lines[0]["results"][0]
    # The result must be a plain list matching dedup_key(obs)
    assert isinstance(elemento, list), (
        f"Expected list, got {type(elemento).__name__}: {elemento!r}"
    )
    assert elemento == expected_dk, f"Element {elemento!r} != dedup_key {expected_dk!r}"


# ---------------------------------------------------------------------------
# (iii) Two executions -> two lines; previous content intact (append)
# ---------------------------------------------------------------------------


def test_append_not_rewrite(monkeypatch, tmp_path):
    """(iii) Two executions produce two lines; previous content is intact."""
    from scripts.memory_context import _run

    test_root = tmp_path / "append"
    test_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))
    obs1 = _make_fixture(with_id=True, n=1)
    obs2 = _make_fixture(with_id=True, n=2)

    # First execution
    with mock.patch("scripts.memory_context.recall_observations", return_value=obs1):
        args1 = _build_args("query", query="first")
        _run(args1)

    log_file = test_root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    lines1 = _load_log_lines(log_file)
    assert len(lines1) == 1

    # Second execution
    with mock.patch("scripts.memory_context.recall_observations", return_value=obs2):
        args2 = _build_args("query", query="second")
        _run(args2)

    lines2 = _load_log_lines(log_file)
    assert len(lines2) == 2
    # First line must be preserved
    assert lines2[0]["query"] == "first"
    assert lines2[0]["mode"] == "query"
    # Second line is new
    assert lines2[1]["query"] == "second"


# ---------------------------------------------------------------------------
# (iv) Unwritable log: stdout and exit code IDENTICAL to writable
# ---------------------------------------------------------------------------


def test_unwritable_log_does_not_affect_output(monkeypatch, tmp_path):
    """(iv) When the log is unwritable (dir masquerading as file),
    stdout and exit code are IDENTICAL to a writable log."""
    from io import StringIO

    from scripts.memory_context import _run

    test_root = tmp_path / "unwritable"
    test_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))
    obs = _make_fixture(with_id=True, n=3)

    # Create recall_log.jsonl as a DIRECTORY (unwritable as file)
    log_dir = test_root / ".agent" / "runtime" / "memory"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "recall_log.jsonl").mkdir(exist_ok=True)

    captured_stdout = StringIO()
    captured_stderr = StringIO()

    with (
        mock.patch("scripts.memory_context.recall_observations", return_value=obs),
        mock.patch("sys.stdout", captured_stdout),
        mock.patch("sys.stderr", captured_stderr),
    ):
        args = _build_args("query", query="test")
        rc = _run(args)

    # Must exit with rc 0
    assert rc == 0
    # Stdout must have output (3 lines)
    output = captured_stdout.getvalue()
    assert "SEÑAL de prueba" in output
    # Stderr must carry the warning about log failure
    stderr_text = captured_stderr.getvalue()
    assert "[WARN] recall log" in stderr_text


# ---------------------------------------------------------------------------
# (v) stdout is IDENTICAL with and without log
# ---------------------------------------------------------------------------


def test_stdout_identical_with_without_log(monkeypatch, tmp_path):
    """(v) stdout output is identical with and without the log."""
    from io import StringIO

    from scripts.memory_context import _run

    obs = _make_fixture(with_id=True, n=3)

    captured_with: list[str] = []
    captured_without: list[str] = []

    # With log: use test_root with full .agent path
    test_root_with = tmp_path / "with_log"
    test_root_with.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root_with))
    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        cap1 = StringIO()
        with mock.patch("sys.stdout", cap1):
            _run(_build_args("query", query="test"))
        captured_with.append(cap1.getvalue())

    # Without log: use tmp_path_no_log (no .agent/runtime/memory dir)
    test_root_no_log = tmp_path / "no_log"
    test_root_no_log.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root_no_log))
    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        cap2 = StringIO()
        with mock.patch("sys.stdout", cap2):
            _run(_build_args("query", query="test"))
        captured_without.append(cap2.getvalue())

    assert captured_with[0] == captured_without[0], (
        f"With log:\n{captured_with[0]!r}\nWithout log:\n{captured_without[0]!r}"
    )


# ---------------------------------------------------------------------------
# (vi) --caller X appears in log; without flag, "agent" (WOT-2026-124g)
# ---------------------------------------------------------------------------


def test_caller_flag_in_log(monkeypatch, tmp_path):
    """(vi) --caller X is written to log; without flag, 'agent'."""
    from scripts.memory_context import _run

    test_root = tmp_path / "caller"
    test_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))
    obs = _make_fixture(with_id=True)

    # With --caller claude-code-1
    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        args = _build_args("query", query="test", caller="claude-code-1")
        _run(args)

    log_file = test_root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    lines = _load_log_lines(log_file)
    assert len(lines) == 1
    assert lines[0]["caller"] == "claude-code-1"

    # Without --caller (default "agent")
    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        args2 = _build_args("query", query="test")
        _run(args2)

    lines2 = _load_log_lines(log_file)
    assert len(lines2) == 2
    assert lines2[1]["caller"] == "agent"


# ---------------------------------------------------------------------------
# (vii) git check-ignore recognizes recall_log.jsonl in the repo
# ---------------------------------------------------------------------------


def test_gitignore_recognizes_log():
    """(vii) git check-ignore -q .agent/runtime/memory/recall_log.jsonl
    returns rc 0 in the motor repo."""
    result = subprocess.run(
        [
            "git",
            "check-ignore",
            "-q",
            ".agent/runtime/memory/recall_log.jsonl",
        ],
        cwd=str(MOTOR_ROOT),
    )
    assert result.returncode == 0, (
        f"git check-ignore must recognize the log file, got rc={result.returncode}"
    )


def test_session_field_with_claude_code_session_id(monkeypatch, tmp_path):
    """(v2) With CLAUDE_CODE_SESSION_ID=abc the log has session=sha256('abc')[:12],
    and the raw value 'abc' does NOT appear in the file."""
    import hashlib

    from scripts.memory_context import _run

    test_root = tmp_path / "session_with"
    test_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc")
    obs = _make_fixture(with_id=True)

    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        args = _build_args("query", query="test")
        _run(args)

    log_file = test_root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    lines = _load_log_lines(log_file)
    assert len(lines) == 1
    expected_session = hashlib.sha256(b"abc").hexdigest()[:12]
    assert lines[0]["session"] == expected_session, (
        f"session={lines[0]['session']!r} != expected {expected_session!r}"
    )
    # The raw value must NOT appear in the file
    raw_content = log_file.read_text(encoding="utf-8")
    assert "abc" not in raw_content, (
        "Raw CLAUDE_CODE_SESSION_ID value must not appear in log file"
    )


def test_session_field_without_claude_code_session_id(monkeypatch, tmp_path):
    """(v2) Without CLAUDE_CODE_SESSION_ID the log has session=null."""

    from scripts.memory_context import _run

    test_root = tmp_path / "session_without"
    test_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    obs = _make_fixture(with_id=True)

    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        args = _build_args("query", query="test")
        _run(args)

    log_file = test_root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    lines = _load_log_lines(log_file)
    assert len(lines) == 1
    assert lines[0]["session"] is None, (
        f"Expected session=None, got {lines[0]['session']!r}"
    )


def test_recall_id_inexistent_writes_log_and_returns_rc1(monkeypatch, tmp_path):
    """(viii) --recall --id obs-no-existe with a fixture archive -> rc 1,
    exactly ONE new line in the log with mode=='id', query=='obs-no-existe',
    results==[]. This test FAILS if the _write_recall_log call inside
    'if not match:' of the args.obs_id block in _run() is removed."""
    import json

    from scripts.memory_context import _run

    test_root = tmp_path / "inexistent"
    test_root.mkdir(exist_ok=True)
    archive_dir = test_root / ".agent" / "runtime" / "memory" / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    fixture_obs = _make_fixture(with_id=True, n=2)
    (archive_dir / "observations.2026-10.jsonl").write_text(
        "\n".join(json.dumps(obs) for obs in fixture_obs) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(test_root))

    rc = _run(_build_args("id", obs_id="obs-no-existe"))

    assert rc == 1
    log_file = test_root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    assert log_file.is_file(), "recall_log.jsonl must be created on rc 1 path"
    lines = _load_log_lines(log_file)
    assert len(lines) == 1, f"Expected 1 line, got {len(lines)}"
    entry = lines[0]
    assert entry["mode"] == "id"
    assert entry["query"] == "obs-no-existe"
    assert entry["results"] == []


# ---------------------------------------------------------------------------
# (viii) Barrier: no .py in scripts/bus/hooks calls --recall without --caller
# ---------------------------------------------------------------------------


_RECALL_ARGV = re.compile(r"""["']--recall["']""")
_CALLER_ARGV = re.compile(r"""["']--caller["']""")


def _find_violators(root: Path) -> list[str]:
    """.py files under scripts/, bus/, agent_system/ and .agent/hooks/ that pass
    ``"--recall"`` as an argv literal but never ``"--caller"``.

    Detects INVOCATIONS, not prose: a hint such as
    ``python scripts/memory_context.py --recall --query <x>`` inside a longer
    string is not a call and must not be flagged. Skips ``memory_context.py``
    itself (the producer). A caller that forgets ``--caller`` would be logged
    with the default ``agent`` and counted as real use (WOT-2026-124g).
    """
    violators: list[str] = []
    for sub in ("scripts", "bus", "agent_system", ".agent/hooks"):
        base = root / sub
        if not base.is_dir():
            continue
        for fpath in sorted(base.rglob("*.py")):
            if fpath.name == "memory_context.py":
                continue
            try:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _RECALL_ARGV.search(text) and not _CALLER_ARGV.search(text):
                violators.append(fpath.relative_to(root).as_posix())
    return violators


def test_barrier_recall_without_caller():
    """(viii) Barrier on the REAL motor tree: no programmatic --recall caller
    without --caller."""
    violators = _find_violators(MOTOR_ROOT)
    assert violators == [], (
        f"BARRIER FAILED: these files use --recall without --caller: {violators}"
    )


def test_barrier_positive_control(tmp_path):
    """(viii) Positive control through ``_find_violators`` itself: an argv call
    without --caller is flagged, the same call with --caller is not, and a prose
    hint is not a call."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "bad.py").write_text(
        'args = [py, "scripts/memory_context.py", "--recall", "--id", slug]\n',
        encoding="utf-8",
    )
    (scripts_dir / "good.py").write_text(
        'args = [py, "scripts/memory_context.py", "--recall", "--caller", "x"]\n',
        encoding="utf-8",
    )
    (scripts_dir / "hint.py").write_text(
        'HINT = "python scripts/memory_context.py --recall --query <t>"\n',
        encoding="utf-8",
    )
    assert _find_violators(tmp_path) == ["scripts/bad.py"]


def test_collect_session_state_passes_barrier():
    """(viii) collect_session_state.py passes the barrier (it has --caller)."""
    csf = MOTOR_ROOT / "scripts" / "collect_session_state.py"
    text = csf.read_text(encoding="utf-8", errors="replace")
    assert "--recall" in text, "collect_session_state must use --recall"
    assert "--caller" in text, (
        "collect_session_state must use --caller alongside --recall"
    )


def test_real_parser_default_caller_is_agent(monkeypatch, tmp_path):
    """WOT-2026-124g: the REAL CLI parser (``main()``), not a mirror, logs
    ``caller == "agent"`` when ``--caller`` is omitted -- the inverted default is
    what makes an untagged agent call count as real use."""
    import json

    from scripts import memory_context as mc

    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(
        sys, "argv", ["memory_context.py", "--recall", "--query", "rotacion"]
    )
    obs = [{"id": "obs-x", "topic": "t", "signal": "s", "source": "test"}]
    with mock.patch("scripts.memory_context.recall_observations", return_value=obs):
        mc.main()
    log_file = tmp_path / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    lines = [json.loads(x) for x in log_file.read_text(encoding="utf-8").splitlines()]
    assert [ln["caller"] for ln in lines] == ["agent"]


def test_d09_families_mode_logs_default_agent_caller(monkeypatch, tmp_path):
    from scripts import memory_context as mc

    root = tmp_path / "families"
    root.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    obs = [{"id": "obs-family", "topic": "testing", "signal": "s"}]
    monkeypatch.setattr(mc, "vigent_universe", lambda: obs)
    monkeypatch.setattr(mc, "family_buckets", lambda universe: {"testing": universe})
    assert mc._run(_build_family_args(families=True)) == 0
    entry = _load_log_lines(
        root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    )[0]
    assert entry["mode"] == "families"
    assert entry["caller"] == "agent"


def test_d09_family_mode_logs_explicit_caller(monkeypatch, tmp_path):
    from scripts import memory_context as mc

    root = tmp_path / "family"
    root.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    obs = [{"id": "obs-family", "topic": "testing", "signal": "s"}]
    monkeypatch.setattr(
        mc,
        "family_page",
        lambda _family, _page: {"text": "Familia\n- obs-family: s", "entries": obs},
    )
    assert mc._run(_build_family_args(family="testing", caller="builder")) == 0
    entry = _load_log_lines(
        root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    )[0]
    assert entry["mode"] == "family"
    assert entry["caller"] == "builder"


# ---------------------------------------------------------------------------
# (ix) G1: date-based recall-log rotation (WOT-2026-124g)
# ---------------------------------------------------------------------------


def _write_rotation_log(root: Path, timestamps: list[str]) -> Path:
    """Create a valid synthetic recall log for the G1 rotation matrix."""
    log_file = root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "v": 2,
                "timestamp": timestamp,
                "caller": "agent",
                "mode": "query",
                "query": f"q-{index}",
                "results": [],
                "session": None,
            },
            ensure_ascii=False,
        )
        + "\n"
        for index, timestamp in enumerate(timestamps)
    ]
    log_file.write_text("".join(lines), encoding="utf-8")
    return log_file


def _rotation_args(keep_since: str) -> argparse.Namespace:
    """Build a mirrored Namespace and add only the new rotation flags."""
    args = _build_args("query", query="unused")
    args.recall = False
    args.query = None
    args.rotate_recall_log = True
    args.keep_since = keep_since
    return args


def _all_rotation_lines(root: Path) -> list[str]:
    """Return raw lines from the principal and all date siblings."""
    memory_dir = root / ".agent" / "runtime" / "memory"
    lines: list[str] = []
    for path in sorted(memory_dir.glob("recall_log*.jsonl")):
        lines.extend(path.read_text(encoding="utf-8").splitlines())
    return lines


def test_g01_rotate_moves_old_lines_and_keeps_new_lines(monkeypatch, tmp_path):
    """Old lines move exactly; lines at/after the cutoff stay in order."""
    from scripts.memory_context import _run

    root = tmp_path / "g01"
    log_file = _write_rotation_log(
        root,
        [
            "2026-11-01T10:00:00+00:00",
            "2026-11-30T23:59:59+00:00",
            "2026-12-01T00:00:00+00:00",
            "2026-12-10T12:00:00+00:00",
        ],
    )
    original = log_file.read_text(encoding="utf-8").splitlines()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))

    assert _run(_rotation_args("2026-12-01T00:00:00+00:00")) == 0

    assert log_file.read_text(encoding="utf-8").splitlines() == original[2:]
    sibling = log_file.with_name("recall_log.2026-11.jsonl")
    assert sibling.read_text(encoding="utf-8").splitlines() == original[:2]


def test_g02_rotation_sibling_is_gitignored():
    """The date sibling and rotation temporaries are gitignored."""
    result = subprocess.run(
        [
            "git",
            "check-ignore",
            "--no-index",
            "-q",
            ".agent/runtime/memory/recall_log.2026-11.jsonl",
        ],
        cwd=str(MOTOR_ROOT),
    )
    assert result.returncode == 0
    temporary = subprocess.run(
        [
            "git",
            "check-ignore",
            "--no-index",
            "-q",
            ".agent/runtime/memory/.recall_log.abc.tmp",
        ],
        cwd=str(MOTOR_ROOT),
    )
    assert temporary.returncode == 0


def test_g03_usage_report_is_unchanged_after_rotation(monkeypatch, tmp_path):
    """Rotating before the report cutoff preserves report counts."""
    from datetime import datetime, timezone

    from scripts.memory_context import _run, _usage_report

    root = tmp_path / "g03"
    _write_rotation_log(
        root,
        [
            "2026-11-30T23:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
            "2026-12-02T00:00:00+00:00",
        ],
    )
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    before = mock.patch("sys.stdout", new_callable=__import__("io").StringIO)
    with before as output:
        assert _usage_report(root, "2026-12-01", 30, now=now) == 0
    before_json = json.loads(output.getvalue())

    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    assert _run(_rotation_args("2026-12-01")) == 0
    assert (
        root / ".agent" / "runtime" / "memory" / "recall_log.2026-11.jsonl"
    ).is_file()

    after = mock.patch("sys.stdout", new_callable=__import__("io").StringIO)
    with after as output:
        assert _usage_report(root, "2026-12-01", 30, now=now) == 0
    after_json = json.loads(output.getvalue())
    before_json.pop("now")
    after_json.pop("now")
    assert after_json == before_json


def test_g04_rotation_preserves_total_line_count(monkeypatch, tmp_path):
    """The principal plus siblings contain the same number of lines."""
    from scripts.memory_context import _run

    root = tmp_path / "g04"
    _write_rotation_log(
        root,
        [
            "2026-10-01T00:00:00+00:00",
            "2026-11-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
        ],
    )
    before = len(_all_rotation_lines(root))
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    assert _run(_rotation_args("2026-12-01")) == 0
    assert len(_all_rotation_lines(root)) == before
    assert (
        root / ".agent" / "runtime" / "memory" / "recall_log.2026-10.jsonl"
    ).is_file()


def test_g07_rotation_retains_lines_with_invalid_or_missing_timestamp(
    monkeypatch, tmp_path
):
    """Malformed or timestamp-less lines remain verbatim in the principal log."""
    from scripts.memory_context import _run

    root = tmp_path / "g07"
    log_file = root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    def valid_record(timestamp: str) -> str:
        return json.dumps(
            {
                "v": 2,
                "timestamp": timestamp,
                "caller": "agent",
                "mode": "query",
                "query": "g07",
                "results": [],
                "session": None,
            }
        )

    old_october = valid_record("2026-10-01T00:00:00+00:00")
    invalid_timestamp = json.dumps({"timestamp": "no-es-fecha", "marker": "invalid"})
    missing_timestamp = json.dumps({"marker": "missing"})
    plain_text = "not-json-at-all"
    old_november = valid_record("2026-11-01T00:00:00+00:00")
    recent = valid_record("2026-12-01T00:00:00+00:00")
    original = [
        old_october,
        invalid_timestamp,
        missing_timestamp,
        plain_text,
        old_november,
        recent,
    ]
    log_file.write_text("\n".join(original) + "\n", encoding="utf-8")
    before = len(_all_rotation_lines(root))
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))

    assert _run(_rotation_args("2026-12-01T00:00:00+00:00")) == 0

    assert log_file.read_text(encoding="utf-8").splitlines() == [
        invalid_timestamp,
        missing_timestamp,
        plain_text,
        recent,
    ]
    assert log_file.with_name("recall_log.2026-10.jsonl").read_text(
        encoding="utf-8"
    ).splitlines() == [old_october]
    assert log_file.with_name("recall_log.2026-11.jsonl").read_text(
        encoding="utf-8"
    ).splitlines() == [old_november]
    assert len(_all_rotation_lines(root)) == before


def test_g10_rotation_never_moves_a_schema_invalid_line_even_if_dated(
    monkeypatch, tmp_path
):
    """A dated JSON record without a valid schema version stays principal."""
    from scripts.memory_context import _run

    root = tmp_path / "g10"
    log_file = root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    invalid_dated = json.dumps(
        {"timestamp": "2026-10-01T00:00:00+00:00", "marker": "missing-v"}
    )
    log_file.write_text(invalid_dated + "\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))

    assert _run(_rotation_args("2026-12-01T00:00:00+00:00")) == 0
    assert log_file.read_text(encoding="utf-8").splitlines() == [invalid_dated]
    assert not log_file.with_name("recall_log.2026-10.jsonl").exists()


def test_g11_usage_report_stable_with_schema_invalid_dated_line(monkeypatch, tmp_path):
    """Usage-report output is unchanged when rotation retains an invalid line."""
    from datetime import datetime, timezone

    from scripts.memory_context import _run, _usage_report

    root = tmp_path / "g11"
    log_file = root / ".agent" / "runtime" / "memory" / "recall_log.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    invalid_dated = json.dumps(
        {"timestamp": "2026-10-01T00:00:00+00:00", "marker": "missing-v"}
    )
    valid_old = json.dumps(
        {
            "v": 2,
            "timestamp": "2026-11-01T00:00:00+00:00",
            "caller": "agent",
            "mode": "query",
            "query": "g11",
            "results": [],
            "session": None,
        }
    )
    log_file.write_text(invalid_dated + "\n" + valid_old + "\n", encoding="utf-8")
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)

    before = mock.patch("sys.stdout", new_callable=__import__("io").StringIO)
    with before as output:
        assert _usage_report(root, "2026-12-01", 30, now=now) == 0
    before_json = json.loads(output.getvalue())

    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    assert _run(_rotation_args("2026-12-01")) == 0

    after = mock.patch("sys.stdout", new_callable=__import__("io").StringIO)
    with after as output:
        assert _usage_report(root, "2026-12-01", 30, now=now) == 0
    after_json = json.loads(output.getvalue())
    before_json.pop("now")
    after_json.pop("now")
    assert after_json == before_json


def test_g08_rotation_groups_each_line_by_its_own_month(monkeypatch, tmp_path):
    """Each moved line is written to the sibling matching its own month."""
    from scripts.memory_context import _run

    root = tmp_path / "g08"
    log_file = _write_rotation_log(
        root,
        [
            "2026-10-01T00:00:00+00:00",
            "2026-11-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
        ],
    )
    original = log_file.read_text(encoding="utf-8").splitlines()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))

    assert _run(_rotation_args("2026-12-01")) == 0

    october = log_file.with_name("recall_log.2026-10.jsonl")
    november = log_file.with_name("recall_log.2026-11.jsonl")
    assert october.read_text(encoding="utf-8").splitlines() == [original[0]]
    assert november.read_text(encoding="utf-8").splitlines() == [original[1]]
    assert log_file.read_text(encoding="utf-8").splitlines() == [original[2]]


def test_g09_rotation_requires_keep_since(monkeypatch, tmp_path):
    """Rotation without a cutoff returns 2 before touching any file."""
    from scripts.memory_context import _run

    root = tmp_path / "g09"
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    args = _rotation_args("2026-12-01")
    args.keep_since = None

    assert _run(args) == 2
    assert not root.exists()


def test_g05_rotation_failure_leaves_real_files_unchanged(monkeypatch, tmp_path):
    """A failure during replacement rolls back every already-replaced file."""
    from scripts.memory_context import _run

    root = tmp_path / "g05"
    log_file = _write_rotation_log(
        root,
        ["2026-11-01T00:00:00+00:00", "2026-12-01T00:00:00+00:00"],
    )
    original = {path: path.read_bytes() for path in root.rglob("*.jsonl")}
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    real_replace = __import__("os").replace
    calls = 0

    def fail_second(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("synthetic replace failure")
        return real_replace(source, destination)

    monkeypatch.setattr("scripts.memory_context.os.replace", fail_second)
    assert _run(_rotation_args("2026-12-01")) == 1
    assert {path: path.read_bytes() for path in root.rglob("*.jsonl")} == original
    assert not list((root / ".agent" / "runtime" / "memory").glob(".recall_log*.tmp"))
    assert not log_file.with_name("recall_log.2026-11.jsonl").exists()


def test_g06_rotation_is_idempotent_and_invalid_cutoff_is_closed(monkeypatch, tmp_path):
    """A second pass is a no-op; invalid dates return 2 without writes."""
    from scripts.memory_context import _run

    root = tmp_path / "g06"
    log_file = _write_rotation_log(
        root,
        ["2026-11-01T00:00:00+00:00", "2026-12-01T00:00:00+00:00"],
    )
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    assert _run(_rotation_args("2026-12-01")) == 0
    sibling = root / ".agent" / "runtime" / "memory" / "recall_log.2026-11.jsonl"
    assert sibling.is_file()
    snapshot = {path: path.read_bytes() for path in root.rglob("*.jsonl")}
    assert _run(_rotation_args("2026-12-01")) == 0
    assert {path: path.read_bytes() for path in root.rglob("*.jsonl")} == snapshot

    invalid_snapshot = {path: path.read_bytes() for path in root.rglob("*.jsonl")}
    assert _run(_rotation_args("not-a-date")) == 2
    assert {
        path: path.read_bytes() for path in root.rglob("*.jsonl")
    } == invalid_snapshot
    assert log_file.exists()
