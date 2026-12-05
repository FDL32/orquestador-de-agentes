#!/usr/bin/env python3
"""Tests for the minimal PreCompact hook contract."""

from __future__ import annotations

import ast
import json
import pathlib
import shutil
import subprocess
import sys
from io import BytesIO, StringIO
from unittest.mock import patch

import pytest

from tests.unit.test_session_start_hook import _run_settings_hook


HOOK_PATH = pathlib.Path(__file__).parents[2] / ".agent" / "hooks"
sys.path.insert(0, str(HOOK_PATH))
import pre_compact_hook as hook  # noqa: E402


class _RaisingStdin:
    def __init__(self, error):
        self.error = error

    def read(self):
        raise self.error


def _assert_exact_hook_result(stdout):
    assert json.loads(stdout.getvalue()) == {"continue": True}


@pytest.mark.parametrize(
    "stdin",
    [
        StringIO(""),
        StringIO("not valid json"),
        StringIO("not-json-but-readable"),
        BytesIO(b"\xff\xfe"),
        _RaisingStdin(UnicodeDecodeError("utf-8", b"", 0, 1, "boom")),
    ],
    ids=["empty", "invalid-json", "non-json", "invalid-bytes", "read-error"],
)
def test_main_always_continues_without_using_stdin(stdin):
    stdout = StringIO()
    with (
        patch.object(sys, "stdin", stdin),
        patch.object(sys, "stdout", stdout),
        pytest.raises(SystemExit) as exc_info,
    ):
        hook.main()

    assert exc_info.value.code == 0
    _assert_exact_hook_result(stdout)


def test_hook_has_no_retired_memory_projection_symbols():
    tree = ast.parse((HOOK_PATH / "pre_compact_hook.py").read_text(encoding="utf-8"))
    retired = {
        "get_compact_context",
        "load_observations_safe",
        "extract_keywords_from_work_plan",
        "score_observation",
        "rank_observations",
        "format_memory_section",
        "_resolve_data_root",
    }
    hits = []
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in retired
        ):
            hits.append(f"definition:{node.name}")
        if isinstance(node, ast.Name) and node.id in retired:
            hits.append(f"name:{node.id}")
        if isinstance(node, ast.Attribute) and node.attr in retired:
            hits.append(f"attribute:{node.attr}")
    assert hits == []


def _synthetic_precompact_fixture(tmp_path):
    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    (motor / ".agent" / "hooks").mkdir(parents=True)
    shutil.copy2(
        HOOK_PATH / "pre_compact_hook.py",
        motor / ".agent" / "hooks" / "pre_compact_hook.py",
    )
    (destino / ".claude").mkdir(parents=True)
    (destino / ".agent" / "config").mkdir(parents=True)
    memory = destino / ".agent" / "runtime" / "memory"
    memory.mkdir(parents=True)
    (destino / ".agent" / "collaboration").mkdir(parents=True)
    settings = pathlib.Path(__file__).parents[2] / ".claude" / "settings.json"
    shutil.copy2(settings, destino / ".claude" / "settings.json")
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(motor)}), encoding="utf-8"
    )
    return motor, destino, memory


def test_real_precompact_with_synthetic_memory_is_exact_ascii_continue(tmp_path):
    _motor, destino, memory = _synthetic_precompact_fixture(tmp_path)
    (memory / "observations.jsonl").write_text(
        '{"topic":"synthetic","signal":"**Memoria relevante**","source":"test"}\n',
        encoding="utf-8",
    )
    (destino / ".agent" / "collaboration" / "work_plan.md").write_text(
        "# synthetic plan \u2014 em dash\n", encoding="utf-8"
    )

    result = _run_settings_hook("PreCompact", b"{}", destino, {})

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert all(byte < 0x80 for byte in result.stdout)
    assert json.loads(result.stdout.decode("utf-8")) == {"continue": True}
    output = result.stdout.decode("utf-8")
    assert "**Memoria relevante**" not in output
    assert "**Memoria del proyecto (L2+L3)**" not in output
    assert "additionalContext" not in output


def test_wot_2026_110a_precompact_stdout_is_ascii_and_exact():
    result = subprocess.run(
        [sys.executable, str(HOOK_PATH / "pre_compact_hook.py")],
        input=b"{}",
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert all(byte < 0x80 for byte in result.stdout)
    assert json.loads(result.stdout.decode("utf-8")) == {"continue": True}
