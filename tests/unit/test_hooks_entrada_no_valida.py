"""Regression coverage for malformed hook input in WOT-2026-595a."""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
P = ROOT / ".agent" / "hooks" / "guard_paths.py"
C = ROOT / ".agent" / "hooks" / "guard_channel_identity.py"
E = ROOT / ".agent" / "hooks" / "claude_guard_entry.py"
T = ROOT / ".agent" / "hooks" / "native_post_tool_hook.py"
K = ROOT / "scripts" / "encoding_post_write_hook.py"


def _deep_json() -> bytes:
    depth = 1000
    while depth <= 10_000_000:
        value = "[" * depth + "]" * depth
        try:
            json.loads(value)
        except RecursionError:
            return ("[" * (depth * 4) + "]" * (depth * 4)).encode("ascii")
        depth *= 2
    pytest.fail("json.loads did not raise RecursionError")


ILEGIBLES = (b"{ MARCA595A", b"", b"5" * 5000, _deep_json)
NO_OBJETO = (b'"MARCA595A"', b'["MARCA595A"]', b"null", b"7")
TI_MALO = ("MARCA595A", ["MARCA595A"], None, 0)


def _environment(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "AGENT_PROJECT_ROOT",
        "FLIGHT_DIR",
        "T3_THREAD_ID",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
    ):
        env.pop(key, None)
    link_dir = tmp_path / "repo" / ".agent" / "config"
    link_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "repo" / ".claude").mkdir()
    (link_dir / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(ROOT)}), encoding="ascii"
    )
    config = tmp_path / "guard-config.json"
    config.write_text("{}", encoding="ascii")
    env["GUARD_PATHS_CONFIG"] = str(config)
    return env


def _run(
    hook: Path,
    payload: bytes,
    tmp_path: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(hook)],
        input=payload,
        cwd=tmp_path / "repo",
        capture_output=True,
        timeout=60,
        env=env,
    )


def _json(payload: object, *, ascii_only: bool = True) -> bytes:
    return json.dumps(payload, ensure_ascii=ascii_only).encode("utf-8")


def _payload_value(value: Callable[[], bytes] | bytes) -> bytes:
    """Materialize a deferred payload when needed."""
    return value() if callable(value) else value


def _assert_blocked(result: subprocess.CompletedProcess[bytes]) -> None:
    stderr = result.stderr.decode("utf-8", errors="replace")
    lines = [line for line in stderr.splitlines() if line.strip()]
    assert result.returncode == 2
    assert len(lines) == 1
    assert "no se entiende la entrada" in stderr
    assert "Traceback" not in stderr
    assert "MARCA595A" not in stderr


@pytest.mark.parametrize("payload", ILEGIBLES, ids=("json", "empty", "integer", "deep"))
@pytest.mark.parametrize("hook", (P, C), ids=("rutas", "canal"))
def test_595a_b01_ilegible_blocks(
    payload: bytes | object, hook: Path, tmp_path: Path
) -> None:
    """Block each unreadable input in each blocking hook."""
    env = _environment(tmp_path)
    _assert_blocked(_run(hook, _payload_value(payload), tmp_path, env))


@pytest.mark.parametrize(
    "payload", NO_OBJETO, ids=("string", "lista", "null", "numero")
)
@pytest.mark.parametrize("hook", (P, C), ids=("rutas", "canal"))
def test_595a_b01_no_objeto_blocks(payload: bytes, hook: Path, tmp_path: Path) -> None:
    """Block each non-object input in each blocking hook."""
    env = _environment(tmp_path)
    _assert_blocked(_run(hook, payload, tmp_path, env))


def test_595a_b01_undecodable_bytes_block(tmp_path: Path) -> None:
    """Block bytes that cannot be decoded as JSON text."""
    env = _environment(tmp_path)
    env["PYTHONIOENCODING"] = "utf-8:strict"
    payload = b'{"x": "\xff MARCA595A"}'
    _assert_blocked(_run(P, payload, tmp_path, env))
    _assert_blocked(_run(C, payload, tmp_path, env))


@pytest.mark.parametrize("value", TI_MALO, ids=("string", "lista", "null", "cero"))
@pytest.mark.parametrize("hook", (P, C), ids=("rutas", "canal"))
def test_595a_b02_bad_tool_input_blocks(
    value: object, hook: Path, tmp_path: Path
) -> None:
    """Block every non-object tool_input value."""
    env = _environment(tmp_path)
    payload = _json({"tool_name": "Write", "tool_input": value})
    _assert_blocked(_run(hook, payload, tmp_path, env))


def test_595a_b03_missing_tool_input_allows(tmp_path: Path) -> None:
    """Allow objects with absent tool_input."""
    env = _environment(tmp_path)
    for payload in ({}, {"tool_name": "Write"}):
        for hook in (P, C):
            result = _run(hook, _json(payload), tmp_path, env)
            assert result.returncode == 0
            assert result.stderr == b""


def test_595a_b04_bad_path_values_block(tmp_path: Path) -> None:
    """Block non-text values for every recognized path key."""
    env = _environment(tmp_path)
    for key in ("file_path", "path", "target_path", "new_path"):
        for value in (7, ["MARCA595A"], {"a": 1}, 0, False, []):
            result = _run(
                P,
                _json({"tool_input": {key: value}}),
                tmp_path,
                env,
            )
            _assert_blocked(result)
            assert f"la clave {key} no es texto" in result.stderr.decode(
                "utf-8", errors="replace"
            )
    safe = tmp_path / "repo" / "ok.md"
    result = _run(
        P,
        _json({"tool_input": {"file_path": str(safe), "path": 7}}),
        tmp_path,
        env,
    )
    _assert_blocked(result)
    assert "la clave path no es texto" in result.stderr.decode(
        "utf-8", errors="replace"
    )


def test_595a_b05_null_and_empty_path_allow(tmp_path: Path) -> None:
    """Preserve null and empty path behavior."""
    env = _environment(tmp_path)
    for value in (None, ""):
        result = _run(P, _json({"tool_input": {"file_path": value}}), tmp_path, env)
        assert result.returncode == 0


@pytest.mark.parametrize(
    "payload",
    (
        b"{ MARCA595A",
        b'"MARCA595A"',
        _json({"tool_input": "MARCA595A"}),
        _json({"tool_input": {"file_path": ["MARCA595A"]}}),
    ),
    ids=("json", "string", "tool-input", "file-path"),
)
def test_595a_b06_security_log_is_sanitized(payload: bytes, tmp_path: Path) -> None:
    """Log malformed blocks without raw input or path fields."""
    env = _environment(tmp_path)
    _assert_blocked(_run(P, payload, tmp_path, env))
    log = (
        tmp_path
        / "repo"
        / ".agent"
        / "runtime"
        / "security"
        / "guard_paths_blocks.jsonl"
    )
    records = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert "no se entiende la entrada" in records[0]["reason"]
    assert "path" not in records[0]
    assert "MARCA595A" not in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("payload", ILEGIBLES, ids=("json", "empty", "integer", "deep"))
@pytest.mark.parametrize("kind", ("root", "tool"), ids=("root", "tool"))
def test_595a_b06_entrypoint_bad_shapes_block(
    payload: Callable[[], bytes] | bytes, kind: str, tmp_path: Path
) -> None:
    """Block malformed shapes and malformed path values at the entrypoint."""
    env = _environment(tmp_path)
    value = _payload_value(payload)
    if kind == "root":
        request = value
    elif kind == "tool":
        request = b'{"tool_input": ' + value + b"}"
    _assert_blocked(_run(E, request, tmp_path, env))


@pytest.mark.parametrize("value", (7, ["MARCA595A"]), ids=("numero", "lista"))
def test_595a_b06_entrypoint_bad_path_values_block(
    value: object, tmp_path: Path
) -> None:
    """Block non-text file_path values at the entrypoint."""
    env = _environment(tmp_path)
    request = _json({"tool_name": "Write", "tool_input": {"file_path": value}})
    _assert_blocked(_run(E, request, tmp_path, env))


@pytest.mark.parametrize("value", NO_OBJETO, ids=("string", "lista", "null", "numero"))
def test_595a_b06_entrypoint_nonobjects_block(value: bytes, tmp_path: Path) -> None:
    """Block every non-object root at the entrypoint."""
    env = _environment(tmp_path)
    _assert_blocked(_run(E, value, tmp_path, env))


@pytest.mark.parametrize("value", TI_MALO, ids=("string", "lista", "null", "cero"))
def test_595a_b06_entrypoint_bad_tool_input_blocks(
    value: object, tmp_path: Path
) -> None:
    """Block every non-object tool_input at the entrypoint."""
    env = _environment(tmp_path)
    _assert_blocked(
        _run(E, _json({"tool_name": "Write", "tool_input": value}), tmp_path, env)
    )


def test_595a_b07_entrypoint_valid_forms_and_protected_suffix(tmp_path: Path) -> None:
    """Keep real Claude forms working while retaining path protection."""
    env = _environment(tmp_path)
    folder = tmp_path / "repo" / "informaci\u00f3n"
    common = {
        "session_id": "12345678-1234-1234-1234-123456789012",
        "transcript_path": str(tmp_path / "transcript.jsonl"),
        "cwd": str(tmp_path / "repo"),
        "permission_mode": "default",
        "hook_event_name": "PreToolUse",
        "tool_use_id": "tool-1",
    }
    payloads = [
        {
            "tool_name": "Write",
            "tool_input": {
                "file_path": str(folder / "nota.md"),
                "content": "acentos \u00e1 \u201ctexto\u201d",
            },
        },
        {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(folder / "nota.md"),
                "old_string": "a",
                "new_string": "acentos \u00e1 \u201ctexto\u201d",
                "replace_all": False,
            },
        },
        {
            "tool_name": "MultiEdit",
            "tool_input": {
                "file_path": str(folder / "nota.md"),
                "edits": [
                    {
                        "old_string": "a",
                        "new_string": "acentos \u00e1 \u201ctexto\u201d",
                    }
                ],
            },
        },
    ]
    for change in payloads:
        result = _run(E, _json({**common, **change}, ascii_only=False), tmp_path, env)
        assert result.returncode == 0, result.stderr
        assert result.stderr == b""
    protected = {
        **common,
        "tool_name": "Write",
        "tool_input": {"file_path": str(folder / ".env"), "content": "x"},
    }
    result = _run(E, _json(protected, ascii_only=False), tmp_path, env)
    assert result.returncode == 2
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert ".env" in stderr
    assert "no se entiende la entrada" not in stderr


@pytest.mark.parametrize("payload", ILEGIBLES, ids=("json", "empty", "integer", "deep"))
def test_595a_b08_native_hook_normalizes_shapes(
    payload: Callable[[], bytes] | bytes, tmp_path: Path
) -> None:
    """Treat malformed post-tool shapes as absent and emit telemetry."""
    env = _environment(tmp_path)
    value = _payload_value(payload)
    result = _run(T, value, tmp_path, env)
    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert json.loads(result.stdout) == {"continue": True}
    telemetry = (
        tmp_path / "repo" / ".agent" / "runtime" / "telemetry" / "tool_usage.jsonl"
    )
    records = [
        json.loads(line) for line in telemetry.read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert records[0]["tool"] == ""


@pytest.mark.parametrize(
    "payload", NO_OBJETO, ids=("string", "lista", "null", "numero")
)
def test_595a_b08_native_hook_nonobjects_are_absent(
    payload: bytes, tmp_path: Path
) -> None:
    """Treat every non-object root as absent in the native hook."""
    env = _environment(tmp_path)
    result = _run(T, payload, tmp_path, env)
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"continue": True}
    assert b"Traceback" not in result.stderr
    telemetry = (
        tmp_path / "repo" / ".agent" / "runtime" / "telemetry" / "tool_usage.jsonl"
    )
    records = telemetry.read_text(encoding="utf-8").splitlines()
    assert len(records) == 1
    assert json.loads(records[0])["tool"] == ""


@pytest.mark.parametrize("value", (7, ["x"], None), ids=("numero", "lista", "null"))
def test_595a_b08_native_hook_bad_names_are_empty(
    value: object, tmp_path: Path
) -> None:
    """Treat every non-text tool name as empty."""
    env = _environment(tmp_path)
    result = _run(T, _json({"tool_name": value}), tmp_path, env)
    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert json.loads(result.stdout) == {"continue": True}
    telemetry = (
        tmp_path / "repo" / ".agent" / "runtime" / "telemetry" / "tool_usage.jsonl"
    )
    records = telemetry.read_text(encoding="utf-8").splitlines()
    assert len(records) == 1
    record = json.loads(records[0])
    assert record["tool"] == ""


@pytest.mark.parametrize(
    "value", ("x", ["x"], 7, None), ids=("string", "lista", "numero", "null")
)
def test_595a_b08_native_hook_bad_read_input_is_unknown(
    value: object, tmp_path: Path
) -> None:
    """Treat every non-object Read input as an unknown file."""
    env = _environment(tmp_path)
    result = _run(T, _json({"tool_name": "Read", "tool_input": value}), tmp_path, env)
    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert json.loads(result.stdout) == {"continue": True}
    telemetry = (
        tmp_path / "repo" / ".agent" / "runtime" / "telemetry" / "tool_usage.jsonl"
    )
    records = telemetry.read_text(encoding="utf-8").splitlines()
    assert len(records) == 1
    record = json.loads(records[0])
    assert record["context"].startswith("Read file unknown")


@pytest.mark.parametrize("error", [RuntimeError, ValueError, RecursionError, TypeError])
def test_595a_b09_native_hook_propagates_post_error(monkeypatch, error) -> None:
    """Let real post-tool failures escape the hook wrapper."""
    spec = importlib.util.spec_from_file_location("native_post_tool_hook_595a", T)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(module)
    post_module = importlib.import_module("hooks.post_tool_hook")
    exception = error("boom")

    def fail(_context: dict[str, object]) -> None:
        raise exception

    monkeypatch.setattr(post_module, "post_tool_hook", fail)
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"tool_name": "Write", "tool_input": {}}))
    )
    with pytest.raises(error) as caught:
        module.main()
    assert caught.value is exception


@pytest.mark.parametrize("payload", ILEGIBLES, ids=("json", "empty", "integer", "deep"))
def test_595a_b08_encoding_hook_skips_bad_shapes(
    payload: Callable[[], bytes] | bytes, tmp_path: Path
) -> None:
    """Skip malformed encoding payloads with the established info message."""
    env = _environment(tmp_path)
    result = _run(K, _payload_value(payload), tmp_path, env)
    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert b"INFO encoding_guard_skipped_no_path" in result.stderr


@pytest.mark.parametrize("side", ("tool_input", "result"), ids=("tool_input", "result"))
@pytest.mark.parametrize("value", ("x", ["x"], 7), ids=("string", "lista", "numero"))
def test_595a_b08_encoding_hook_skips_bad_sides(
    side: str, value: object, tmp_path: Path
) -> None:
    """Skip malformed values on either payload side."""
    env = _environment(tmp_path)
    result = _run(K, _json({side: value}), tmp_path, env)
    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert b"INFO encoding_guard_skipped_no_path" in result.stderr


@pytest.mark.parametrize(
    "payload", NO_OBJETO, ids=("string", "lista", "null", "numero")
)
def test_595a_b08_encoding_hook_skips_nonobjects(
    payload: bytes, tmp_path: Path
) -> None:
    """Skip every non-object encoding payload."""
    env = _environment(tmp_path)
    result = _run(K, payload, tmp_path, env)
    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert b"INFO encoding_guard_skipped_no_path" in result.stderr


def test_595a_b08_encoding_hook_skips_bad_utf8(tmp_path: Path) -> None:
    """Skip bytes that cannot be decoded as JSON."""
    env = _environment(tmp_path)
    result = _run(K, b'{"x": "\xff"}', tmp_path, env)
    assert result.returncode == 0
    assert b"Traceback" not in result.stderr
    assert b"INFO encoding_guard_skipped_no_path" in result.stderr


def test_595a_b08_encoding_hook_checks_other_side(tmp_path: Path) -> None:
    """Continue checking the other payload side when one side is malformed."""
    env = _environment(tmp_path)
    target = tmp_path / "repo" / "bom.md"
    target.write_bytes(b"\xef\xbb\xbftext\n")
    for payload in (
        {"tool_input": ["x"], "result": {"filePath": str(target)}},
        {"tool_input": {"file_path": str(target)}, "result": ["x"]},
    ):
        result = _run(K, _json(payload), tmp_path, env)
        assert result.returncode == 1
        assert b"ERROR bom" in result.stderr
