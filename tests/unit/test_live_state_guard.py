"""Focused contract tests for the WOT-2026-176h live-state audit hook."""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests import conftest as guard


CONTROL_NODEID = "tests/unit/test_live_state_guard.py::test_block_mode_rejects_unallowlisted_live_open"
ALLOWLIST_PATH = Path(__file__).parents[1] / "live_state_guard_allowlist.txt"


def _reset_guard_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Reset the module-local census state for a deterministic focused test.

    Before: the test process may already have recorded an event while pytest
    imported modules.
    During: replace only the runtime output location and in-memory set.
    After: subsequent assertions observe only events emitted by this test.
    """
    monkeypatch.setattr(guard, "_LIVE_STATE_GUARD_OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(guard, "_LIVE_STATE_GUARD_ENTRIES", {})
    monkeypatch.setattr(guard, "_LIVE_STATE_GUARD_SEEN", set())
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", None)
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_PHASE", "import")
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_EVAL", False)
    monkeypatch.setattr(guard, "_LIVE_STATE_GUARD_MODE", "record")


def _live_path() -> Path:
    """Return a path under the contract's always-live ``.codex`` root."""
    return Path.home() / ".codex" / "wot-2026-176h-probe.txt"


def _run_child_probe(
    mode: str, script_path: Path, plugin_path: Path
) -> subprocess.CompletedProcess[str]:
    """Run a tiny pytest child with the requested guard mode.

    Before: ``script_path`` contains one test that writes under ``~/.codex``.
    During: execute the real pytest configuration in this repository. The
        script may be outside the repository (WOT-2026-069k), so the child
        always uses an explicit root, config, collection cut, and
        ``tests.conftest`` plugin. With the cut, ``tests/conftest.py`` is not
        loaded by ascent; it is loaded explicitly, or the child would run with
        no guard at all. The collection cut is the WOT-2026-176l boundary that
        prevents sibling temporary directories from being scanned.
    After: return the child's stdout/stderr and real return code.
    """
    env = os.environ.copy()
    previous_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(plugin_path.parent) + (
        os.pathsep + previous_pythonpath if previous_pythonpath else ""
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(script_path),
            "-q",
            "--override-ini",
            f"live_state_guard={mode}",
            "--rootdir",
            str(guard.PROJECT_ROOT),
            "-c",
            str(guard.PROJECT_ROOT / "pytest.ini"),
            "--confcutdir",
            str(script_path.parent),
            "-p",
            "tests.conftest",
            "-p",
            plugin_path.stem,
        ],
        cwd=guard.PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_module_level_audit_hook_is_registered_in_isolated_process() -> None:
    """Importing conftest registers exactly one audit bridge at module load."""
    script = f"""
import importlib.util
import pathlib
import sys

calls = []
sys.addaudithook = lambda callback: calls.append(callback)
path = pathlib.Path({str(guard.PROJECT_ROOT / "tests" / "conftest.py")!r})
spec = importlib.util.spec_from_file_location('wot176h_probe_conftest', path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert len(calls) == 1, len(calls)
assert calls[0].__name__ == '_live_state_guard_bridge'
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=guard.PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_live_roots_are_narrow_and_exclusions_have_priority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Included roots are live, while repo/TEMP/worktrees always stay excluded."""
    assert guard._is_live_state_path(Path.home() / ".codex" / "state.json")
    assert guard._is_live_state_path(
        Path.home() / ".t3" / "userdata" / "logs" / "provider.log"
    )
    assert not guard._is_live_state_path(guard.PROJECT_ROOT / "tests" / "fixture.txt")
    assert not guard._is_live_state_path(guard.REAL_SYSTEM_TEMP / "fixture.txt")
    assert not guard._is_live_state_path(
        Path.home() / ".t3" / "worktrees" / "sibling" / "fixture.txt"
    )
    assert not guard._is_live_state_path(
        Path.home() / "fake_.t3" / "userdata" / "logs" / "fixture.txt"
    )
    fake_project_root = Path.home() / ".t3" / "worktrees" / "fake-motor-checkout"
    normalized_fake_project_root = guard._live_state_guard_normalize_path(
        fake_project_root
    )
    assert normalized_fake_project_root is not None
    monkeypatch.setattr(
        guard,
        "_LIVE_STATE_GUARD_EXCLUDED_ROOTS",
        (*guard._LIVE_STATE_GUARD_EXCLUDED_ROOTS, normalized_fake_project_root),
    )
    repo_path_with_t3_prefix = fake_project_root / "inside-worktree.txt"
    assert (
        str(repo_path_with_t3_prefix)
        .lower()
        .startswith(str(Path.home() / ".t3").lower())
    )
    assert not guard._is_live_state_path(repo_path_with_t3_prefix)


@pytest.mark.eval
def test_eval_open_is_exempt_in_block_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An eval test may touch a live root without becoming a block violation."""
    _reset_guard_state(monkeypatch, tmp_path)
    monkeypatch.setattr(guard, "_LIVE_STATE_GUARD_MODE", "block")
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", "eval-node")
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_EVAL", True)

    guard._live_state_guard_callback("open", (_live_path(), "r", 0))

    entry = next(iter(guard._LIVE_STATE_GUARD_ENTRIES.values()))
    assert entry["eval_exempt"] is True
    assert entry["violation"] is False


def test_non_eval_open_is_a_block_violation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The same live open is rejected when the test is not marked eval."""
    _reset_guard_state(monkeypatch, tmp_path)
    monkeypatch.setattr(guard, "_LIVE_STATE_GUARD_MODE", "block")
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", "normal-node")

    with pytest.raises(guard.LiveStateGuardError, match="normal-node"):
        guard._live_state_guard_callback("open", (_live_path(), "r", 0))


def test_record_mode_never_fails_for_unallowlisted_live_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Record mode records a live open but does not raise."""
    _reset_guard_state(monkeypatch, tmp_path)
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", "record-node")

    guard._live_state_guard_callback("open", (_live_path(), "r", 0))

    assert len(guard._LIVE_STATE_GUARD_ENTRIES) == 1


def test_worker_output_paths_are_distinct_and_aggregator_merges_entries(
    tmp_path: Path,
) -> None:
    """Each worker owns one deterministic file and aggregation preserves both."""
    worker_zero = guard._live_state_guard_output_path("gw0", tmp_path)
    worker_one = guard._live_state_guard_output_path("gw1", tmp_path)
    assert worker_zero != worker_one

    worker_zero.write_text(
        json.dumps(
            {
                "worker_id": "gw0",
                "entries": [{"attribution": "node-0", "path": "a"}],
            }
        ),
        encoding="utf-8",
    )
    worker_one.write_text(
        json.dumps(
            {
                "worker_id": "gw1",
                "entries": [{"attribution": "node-1", "path": "b"}],
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "aggregate.json"
    result = subprocess.run(
        [
            sys.executable,
            str(
                guard.PROJECT_ROOT
                / "scripts"
                / "tools"
                / "aggregate_live_state_guard.py"
            ),
            "--input-dir",
            str(tmp_path),
            "--output",
            str(output),
        ],
        cwd=guard.PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert {entry["attribution"] for entry in payload["entries"]} == {
        "node-0",
        "node-1",
    }


def test_attribution_uses_nodeid_or_explicit_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every recorded entry carries a nodeid or an explicit lifecycle phase."""
    _reset_guard_state(monkeypatch, tmp_path)
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", "node-in-test")
    guard._live_state_guard_callback("open", (_live_path(), "r", 0))
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", None)
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_PHASE", "collection")
    guard._live_state_guard_callback(
        "open", (Path.home() / ".codex" / "phase-probe.txt", "r", 0)
    )

    entries = list(guard._LIVE_STATE_GUARD_ENTRIES.values())
    assert {entry["attribution"] for entry in entries} == {
        "node-in-test",
        "collection",
    }
    assert all(entry["attribution"] for entry in entries)


def test_reentrancy_guard_prevents_recursive_classification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Writing the census cannot recursively classify its own output open."""
    _reset_guard_state(monkeypatch, tmp_path)
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", "reentry-node")
    monkeypatch.setattr(guard, "_is_live_state_path", lambda value: True)
    calls = {"classifications": 0}
    original = guard._live_state_guard_classify

    def counted(*args, **kwargs):
        calls["classifications"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(guard, "_live_state_guard_classify", counted)
    original_writer = guard._write_live_state_guard_census

    def writer(entry):
        guard._LIVE_STATE_GUARD_REENTRANT = True
        try:
            guard._live_state_guard_callback(
                "open", (str(guard._live_state_guard_output_path()), "w", 0)
            )
        finally:
            guard._LIVE_STATE_GUARD_REENTRANT = False
        return original_writer(entry)

    monkeypatch.setattr(guard, "_write_live_state_guard_census", writer)
    guard._live_state_guard_callback("open", (_live_path(), "r", 0))

    assert calls["classifications"] == 1


def test_block_and_record_modes_work_in_real_pytest_children(tmp_path: Path) -> None:
    """The ini option controls isolated child sessions without changing pytest.ini.

    Before: create sibling probe, trap, and plugin directories under ``tmp_path``.
        The trap is beside the script directory, so an uncapped child collection
        scans it and fails before record mode can return zero.
    During: run exactly one record child and one block child with the same probe
        and a plugin that rejects collection of the uniquely named trap.
    After: verify record succeeds and block reports both the guard event and
        the probe test when the collection boundary is active.
    """
    probe_dir = tmp_path / "probe"
    trap_dir = tmp_path / f"trap_176l_{uuid.uuid4().hex[:8]}"
    plugin_dir = tmp_path / "plugin"
    probe_dir.mkdir()
    trap_dir.mkdir()
    plugin_dir.mkdir()

    script = probe_dir / "test_live_state_probe.py"
    script.write_text(
        "from pathlib import Path\n"
        "def test_probe():\n"
        "    target = Path.home() / '.codex' / 'wot-2026-176h-child.txt'\n"
        "    target.parent.mkdir(parents=True, exist_ok=True)\n"
        "    target.write_text('probe', encoding='utf-8')\n"
        "    target.unlink()\n",
        encoding="utf-8",
    )
    plugin_path = plugin_dir / "wot_176l_trap_plugin.py"
    plugin_path.write_text(
        "import pytest\n"
        "\n"
        f"TRAP_NAME = {trap_dir.name!r}\n"
        "\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_ignore_collect(collection_path):\n"
        "    if collection_path.name == TRAP_NAME:\n"
        "        raise PermissionError(f'live-state trap: {collection_path}')\n"
        "    return None\n",
        encoding="utf-8",
    )

    record = _run_child_probe("record", script, plugin_path)
    assert record.returncode == 0, record.stdout + record.stderr
    block = _run_child_probe("block", script, plugin_path)
    block_output = block.stdout + block.stderr
    assert block.returncode != 0, block_output
    assert "wot-2026-176h-child.txt" in block_output, block_output
    assert "test_probe" in block_output, block_output


def test_allowlist_format_and_control_nodeid_are_independent() -> None:
    """Allowlist lines require a nodeid, owning ticket, and nonempty reason."""
    lines = ALLOWLIST_PATH.read_text(encoding="utf-8").splitlines()
    pattern = re.compile(r"^\S+ # WOT-2026-\w+ .+$")
    real_lines = [
        line for line in lines if line.strip() and not line.lstrip().startswith("#")
    ]
    assert real_lines
    assert all(pattern.fullmatch(line) for line in real_lines)
    assert CONTROL_NODEID not in real_lines
    malformed = ["tests/unit/test_fake.py::test_fake # missing-ticket"]
    assert [line for line in malformed if not pattern.fullmatch(line)]


def test_limits_document_subprocess_and_stat_boundaries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The documented limits remain observable: stat and child opens are absent."""
    text = inspect.getdoc(guard._live_state_guard_callback) or ""
    assert "subprocess" in text.lower()
    assert "os.stat" in text
    assert "path.is_file" in text.lower()
    _reset_guard_state(monkeypatch, tmp_path)
    live = _live_path()
    live.is_file()
    with contextlib.suppress(FileNotFoundError):
        os.stat(live)
    assert not guard._LIVE_STATE_GUARD_ENTRIES

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; "
            "p=Path.home()/'.codex'/'wot-2026-176h-grandchild.txt'; "
            "p.parent.mkdir(parents=True, exist_ok=True); "
            "p.write_text('child', encoding='utf-8'); p.unlink()",
        ],
        cwd=guard.PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert not guard._LIVE_STATE_GUARD_ENTRIES


def test_deduplicates_same_attribution_and_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Repeated opens of one pair produce one census entry."""
    _reset_guard_state(monkeypatch, tmp_path)
    monkeypatch.setattr(guard, "_LIVE_STATE_CURRENT_NODEID", "same-node")
    guard._live_state_guard_callback("open", (_live_path(), "r", 0))
    guard._live_state_guard_callback("open", (_live_path(), "r", 0))
    assert len(guard._LIVE_STATE_GUARD_ENTRIES) == 1

    source = inspect.getsource(guard._live_state_guard_classify)
    assert ".resolve(" not in source
    assert ".stat(" not in source


def test_non_string_audit_argument_is_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file descriptor argument is ignored before path normalization."""
    _reset_guard_state(monkeypatch, tmp_path)
    guard._live_state_guard_callback("open", (3, "r", 0))
    assert not guard._LIVE_STATE_GUARD_ENTRIES


def test_reload_keeps_one_bridge_and_forwards_to_current_classifier() -> None:
    """Reloading replaces the classifier while retaining one stable bridge."""
    script = f"""
import importlib
import importlib
import pathlib
import sys

calls = []
sys.addaudithook = lambda callback: calls.append(callback)
path = pathlib.Path({str(guard.PROJECT_ROOT / "tests" / "conftest.py")!r})
sys.path.insert(0, str(path.parent))
import conftest as module
bridge = calls[0]
seen = []
sys._codex_live_state_guard_classifier = lambda event, args: seen.append('old')
module = importlib.reload(module)
assert len(calls) == 1, len(calls)
sys._codex_live_state_guard_classifier = lambda event, args: seen.append('current')
bridge('open', ('ignored', 'r', 0))
assert seen == ['current'], seen
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=guard.PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("mode", ["block", "record"])
def test_secondary_conftest_load_cannot_replace_active_guard(mode: str) -> None:
    """A second conftest namespace cannot usurp the live classifier."""
    script = f"""
import importlib
import importlib.util
import pathlib
import sys

calls = []
native_addaudithook = sys.addaudithook
def counting_addaudithook(callback):
    calls.append(callback)
    native_addaudithook(callback)
sys.addaudithook = counting_addaudithook
path = pathlib.Path({str(guard.PROJECT_ROOT / "tests" / "conftest.py")!r})
sys.path.insert(0, str(path.parent))
import conftest as canonical
canonical._LIVE_STATE_GUARD_MODE = {mode!r}
canonical._LIVE_STATE_CURRENT_NODEID = 'secondary-load-node'
canonical._LIVE_STATE_CURRENT_PHASE = 'call'
spec = importlib.util.spec_from_file_location('conftest_secondary', path)
secondary = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(secondary)
assert len(calls) == 1, len(calls)
assert sys._codex_live_state_guard_classifier is canonical._live_state_guard_callback
target = pathlib.Path.home() / '.codex' / 'wot-2026-176h-secondary.txt'
if {mode!r} == 'block':
    try:
        target.write_text('probe', encoding='utf-8')
    except canonical.LiveStateGuardError:
        pass
    else:
        raise AssertionError('secondary conftest load bypassed block mode')
else:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('probe', encoding='utf-8')
    target.unlink()
    entries = list(canonical._LIVE_STATE_GUARD_ENTRIES.values())
    assert entries, entries
    assert entries[-1]['nodeid'] == 'secondary-load-node', entries[-1]
    assert entries[-1]['phase'] == 'call', entries[-1]
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=guard.PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
