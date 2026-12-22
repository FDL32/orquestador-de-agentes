"""Tests for the canonical Claude guard entrypoint (WOT-2026-003c, WOT-2026-038c)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent.parent / ".agent" / "hooks")
)

import claude_guard_entry as entry


def _make_repo(tmp_path: Path, *, with_guard: bool, guard_exit: int = 7) -> Path:
    """Create a fake repo with a .claude marker and optional stub guard_paths.py."""
    (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
    if with_guard:
        hooks = tmp_path / ".agent" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "guard_paths.py").write_text(
            f"import sys; sys.stdin.buffer.read(); sys.exit({guard_exit})\n",
            encoding="utf-8",
        )
    return tmp_path


def _make_repo_with_recording_guard(tmp_path: Path) -> Path:
    """Create a fake repo whose stub guard records its own real cwd and
    applies the SAME "inside cwd or exit 2" rule as the real guard_paths.py.

    Used to prove WHICH root the entrypoint actually invoked guard_paths
    with (not just the exit code): the stub writes ``Path.cwd()`` to
    ``<tmp_path>/_cwd_seen.txt`` (an absolute, test-controlled sentinel path)
    ONLY when it accepts the payload path as being inside its own cwd --
    mirroring ``guard_paths._is_within_repo`` well enough that a request
    which entry.py mis-routes to the wrong root is correctly rejected here
    too, instead of a naive stub always returning 0.
    """
    (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
    hooks = tmp_path / ".agent" / "hooks"
    hooks.mkdir(parents=True)
    sentinel = tmp_path / "_cwd_seen.txt"
    (hooks / "guard_paths.py").write_text(
        "import sys, json\n"
        "from pathlib import Path\n"
        "data = sys.stdin.buffer.read()\n"
        "try:\n"
        "    payload = json.loads(data.decode('utf-8'))\n"
        "except Exception:\n"
        "    payload = {}\n"
        "tool_input = payload.get('tool_input', {}) if isinstance(payload, dict) else {}\n"
        "paths = [v for k, v in tool_input.items() "
        "if k in ('file_path', 'path', 'target_path', 'new_path') and isinstance(v, str)]\n"
        "cwd = Path.cwd()\n"
        "def _within(p):\n"
        "    try:\n"
        "        Path(p).resolve().relative_to(cwd)\n"
        "        return True\n"
        "    except ValueError:\n"
        "        return False\n"
        "if paths and not all(_within(p) for p in paths):\n"
        "    sys.exit(2)\n"
        f"Path({str(sentinel)!r}).write_text(str(cwd), encoding='utf-8')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    return tmp_path


def _link(destino: Path, motor: Path) -> None:
    """Write a real motor_destination_link.json in ``destino`` pointing at ``motor``."""
    cfg = destino / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps(
            {
                "motor_root": str(motor.resolve()),
                "destination_root": str(destino.resolve()),
            }
        ),
        encoding="utf-8",
    )


def _payload(*file_paths: str) -> bytes:
    if len(file_paths) == 1:
        tool_input: dict[str, object] = {"file_path": file_paths[0]}
    else:
        # Simulate a bulk-ish payload: multiple path-bearing keys in one call.
        keys = ["file_path", "path", "target_path", "new_path"]
        tool_input = {keys[i]: fp for i, fp in enumerate(file_paths)}
    return json.dumps({"tool_input": tool_input}).encode("utf-8")


def _flight_entry_topology(
    tmp_path: Path, *, registry_status: str | None = "ACTIVA (test)"
) -> tuple[Path, Path, Path]:
    """Build the real hook topology used by the Source-5 entrypoint tests.

    Before: ``tmp_path`` is empty and ``registry_status`` selects an active,
    settled or absent IM registration.
    During: creates a principal checkout, a two-way motor worktree, a destino
    whose link points to the principal, and copies the production hook plus
    conformance module into the worktree.
    After: returns ``(worktree, destino, flight)`` without touching the source
    repository.
    """
    root = Path(__file__).resolve().parents[2]
    principal = tmp_path / "principal"
    worktree = tmp_path / "flight-worktree"
    destino = tmp_path / "D"
    flight = destino / ".agent" / "runtime" / "flight" / "cell-1"

    (principal / ".git").mkdir(parents=True)
    (principal / ".claude").mkdir()
    (principal / ".agent" / "config").mkdir(parents=True)
    (principal / ".agent" / "hooks").mkdir(parents=True)
    (principal / "bus").mkdir()
    shutil.copy2(
        root / ".agent/hooks/guard_paths.py", principal / ".agent/hooks/guard_paths.py"
    )
    shutil.copy2(
        root / "bus/paired_destination.py", principal / "bus/paired_destination.py"
    )
    shutil.copy2(
        root / ".agent/config/agents.json", principal / ".agent/config/agents.json"
    )
    (principal / ".agent/config/motor_workspace.txt").write_text(
        "D\n", encoding="utf-8"
    )
    (principal / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    worktree.mkdir()
    (worktree / ".claude").mkdir()
    (worktree / ".agent" / "hooks").mkdir(parents=True)
    (worktree / ".agent" / "config").mkdir(parents=True)
    (worktree / "scripts" / "flight").mkdir(parents=True)
    for filename in ("guard_paths.py", "guard_model_level.py"):
        shutil.copy2(
            root / ".agent" / "hooks" / filename,
            worktree / ".agent" / "hooks" / filename,
        )
    shutil.copy2(
        root / ".agent/config/agents.json", worktree / ".agent/config/agents.json"
    )
    shutil.copy2(
        root / "scripts/flight/check_cell_conformance.py",
        worktree / "scripts/flight/check_cell_conformance.py",
    )
    gitdir = principal / ".git" / "worktrees" / worktree.name
    gitdir.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (gitdir / "HEAD").write_text("ref: refs/heads/implantador/cell\n", encoding="utf-8")
    (gitdir / "gitdir").write_text(str(worktree / ".git"), encoding="utf-8")

    destino.mkdir()
    (destino / ".claude").mkdir()
    (destino / ".agent" / "config").mkdir(parents=True)
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(principal.resolve())}), encoding="utf-8"
    )
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    if registry_status is not None:
        (flight / "session_registry.json").write_text(
            json.dumps(
                {
                    "sessions": [
                        {
                            "role": "implantacion",
                            "status": registry_status,
                            "worktree": str(worktree.resolve()),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
    return worktree, destino, flight


class TestFlightRegistrationAuthorizedRoots:
    """WOT-2026-531 R3: entrypoint authorization follows the flight predicate."""

    def _run_write(
        self, worktree: Path, destino: Path, *, flight_dir: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        payload = {
            "tool_name": "Write",
            "tool_input": {"file_path": str(destino / "src" / "main.py")},
        }
        env = os.environ.copy()
        for key in ("FLIGHT_DIR", "AGENT_PROJECT_ROOT", "T3_THREAD_ID"):
            env.pop(key, None)
        if flight_dir is not None:
            env["FLIGHT_DIR"] = str(flight_dir)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return subprocess.run(
            [
                sys.executable,
                str(
                    Path(__file__).resolve().parents[2]
                    / ".agent/hooks/claude_guard_entry.py"
                ),
            ],
            input=json.dumps(payload),
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def test_registered_worktree_authorizes_destino_write_end_to_end(self, tmp_path):
        """Positive: Source 5 selects D and the real entrypoint returns rc 0."""
        worktree, destino, _flight = _flight_entry_topology(tmp_path)
        result = self._run_write(worktree, destino)
        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize(
        "status", [None, "SETTLED"], ids=["unregistered", "settled"]
    )
    def test_unregistered_or_settled_worktree_returns_literal_rc_2(
        self, tmp_path, status
    ):
        """Negative: absent and settled registrations cannot widen roots."""
        worktree, destino, _flight = _flight_entry_topology(
            tmp_path, registry_status=status
        )
        result = self._run_write(worktree, destino)
        assert result.returncode == 2
        assert "fuera del repo" in result.stderr

    def test_flight_dir_cannot_authorize_unregistered_worktree(self, tmp_path):
        """An existing FLIGHT_DIR never widens entrypoint authorization."""
        worktree, destino, _flight = _flight_entry_topology(
            tmp_path, registry_status=None
        )
        result = self._run_write(worktree, destino, flight_dir=tmp_path)
        assert result.returncode == 2
        assert "fuera del repo" in result.stderr

    def test_flight_dir_callsite_mutation_would_fail_open(self, tmp_path, monkeypatch):
        """Mutation: omitting the kwarg makes an existing FLIGHT_DIR authorize D."""
        worktree, destino, _flight = _flight_entry_topology(
            tmp_path, registry_status=None
        )
        monkeypatch.setenv("FLIGHT_DIR", str(tmp_path))
        current = self._run_write(worktree, destino, flight_dir=tmp_path)
        assert current.returncode == 2
        assert "fuera del repo" in current.stderr

        def legacy_resolver(repo_root: Path) -> Path | None:
            module_path = repo_root / ".agent" / "hooks" / "guard_model_level.py"
            spec = importlib.util.spec_from_file_location(
                "legacy_guard_model_entry", module_path
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            flight = module._flight_from_root(repo_root)
            return destino if flight is not None else None

        monkeypatch.setattr(
            entry, "_resolve_destino_via_flight_registration", legacy_resolver
        )
        monkeypatch.setattr(entry, "resolve_repo_root", lambda _start=None: worktree)
        payload = {
            "tool_name": "Write",
            "tool_input": {"file_path": str(destino / "src" / "main.py")},
        }
        monkeypatch.setattr(
            entry.sys,
            "stdin",
            io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8"))),
        )
        legacy_rc = entry.main([])
        assert legacy_rc == 0

    def test_foreign_topology_stays_blocked(self, tmp_path, monkeypatch):
        """A repo root unrelated to the registered principal cannot authorize D."""
        _worktree, destino, _flight = _flight_entry_topology(tmp_path)
        foreign = tmp_path / "foreign"
        (foreign / ".claude").mkdir(parents=True)
        (foreign / ".git").mkdir()
        foreign_hooks = foreign / ".agent" / "hooks"
        foreign_hooks.mkdir(parents=True)
        shutil.copy2(
            Path(__file__).resolve().parents[2] / ".agent/hooks/guard_paths.py",
            foreign_hooks / "guard_paths.py",
        )
        result = self._run_write(foreign, destino)
        assert result.returncode == 2
        assert "fuera del repo" in result.stderr

    def test_registered_worktree_mutation_without_source_5_is_blocked(
        self, tmp_path, monkeypatch
    ):
        """Mutation: disabling Source 5 removes the positive authorization."""
        worktree, destino, _flight = _flight_entry_topology(tmp_path)
        monkeypatch.setattr(
            entry, "_resolve_destino_via_flight_registration", lambda _root: None
        )
        monkeypatch.setattr(entry, "resolve_repo_root", lambda _start=None: worktree)
        payload = {
            "tool_name": "Write",
            "tool_input": {"file_path": str(destino / "src" / "main.py")},
        }
        monkeypatch.setattr(
            entry.sys,
            "stdin",
            io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8"))),
        )
        seen_cwds: list[Path] = []

        def fake_guard_run(args, *, input, cwd):
            del args, input
            seen_cwds.append(Path(cwd).resolve())
            return subprocess.CompletedProcess(
                args=[], returncode=0 if seen_cwds[-1] == destino.resolve() else 2
            )

        monkeypatch.setattr(entry.subprocess, "run", fake_guard_run)
        assert entry.main([]) == 2
        assert seen_cwds == [worktree.resolve()]


class TestResolveRepoRoot:
    def test_finds_claude_ancestor(self, tmp_path: Path):
        repo = _make_repo(tmp_path, with_guard=False)
        sub = repo / "a" / "b"
        sub.mkdir(parents=True)
        assert entry.resolve_repo_root(str(sub)) == repo


class TestResolveGuardPaths:
    def test_own_guard_resolves(self, tmp_path: Path):
        repo = _make_repo(tmp_path, with_guard=True)
        assert (
            entry.resolve_guard_paths(repo)
            == repo / ".agent" / "hooks" / "guard_paths.py"
        )

    def test_via_motor_link(self, tmp_path: Path):
        motor = _make_repo(tmp_path / "motor", with_guard=True)
        destino = tmp_path / "destino"
        (destino / ".agent" / "config").mkdir(parents=True)
        (destino / ".claude").mkdir()
        (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
            json.dumps({"motor_root": str(motor)}), encoding="utf-8"
        )
        assert (
            entry.resolve_guard_paths(destino)
            == motor / ".agent" / "hooks" / "guard_paths.py"
        )

    def test_no_guard_no_link_returns_none(self, tmp_path: Path):
        repo = _make_repo(tmp_path, with_guard=False)
        assert entry.resolve_guard_paths(repo) is None

    def test_malformed_link_returns_none(self, tmp_path: Path):
        destino = _make_repo(tmp_path, with_guard=False)
        (destino / ".agent" / "config").mkdir(parents=True)
        (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
            "{ not valid json", encoding="utf-8"
        )
        assert entry.resolve_guard_paths(destino) is None


def _set_stdin(monkeypatch, payload: bytes = b"{}") -> None:
    monkeypatch.setattr(
        "sys.stdin",
        type(
            "S",
            (),
            {"buffer": type("B", (), {"read": staticmethod(lambda: payload)})()},
        )(),
    )


class TestMain:
    def test_no_guard_fails_closed(self, tmp_path: Path, monkeypatch, capsys):
        repo = _make_repo(tmp_path, with_guard=False)
        monkeypatch.chdir(repo)
        _set_stdin(monkeypatch)
        assert entry.main([str(repo)]) == 2
        assert "SECURITY HOOK INACTIVE" in capsys.readouterr().err

    def test_runs_resolved_guard(self, tmp_path: Path, monkeypatch):
        repo = _make_repo(tmp_path, with_guard=True, guard_exit=7)
        _set_stdin(monkeypatch)
        # main delegates to the stub guard which exits 7.
        assert entry.main([str(repo)]) == 7


def _write_stub_hook(path: Path, exit_code: int) -> None:
    path.write_text(
        f"import sys; sys.stdin.buffer.read(); sys.exit({exit_code})\n",
        encoding="utf-8",
    )


class TestChannelIdentityChaining:
    """WOT-2026-089x: claude_guard_entry.py chains guard_channel_identity.py
    AFTER guard_paths.py, only when guard_paths.py exits 0. This is the
    router design chosen instead of a second settings.json entry, because
    check_claude_settings_portability.py rejects any non-canonical command
    under PreToolUse/Write|Edit|MultiEdit -- the fixed bootstrap is the only
    place a second guard can be chained without widening that gate."""

    def test_channel_guard_absent_does_not_block(self, tmp_path: Path, monkeypatch):
        # guard_paths.py passes (exit 0), no guard_channel_identity.py present
        # at all -- additive guard's absence must never block an otherwise
        # authorized write.
        repo = _make_repo(tmp_path, with_guard=True, guard_exit=0)
        _set_stdin(monkeypatch)
        assert entry.main([str(repo)]) == 0

    def test_channel_guard_runs_and_blocks_after_guard_paths_passes(
        self, tmp_path: Path, monkeypatch
    ):
        repo = _make_repo(tmp_path, with_guard=True, guard_exit=0)
        _write_stub_hook(
            repo / ".agent" / "hooks" / "guard_channel_identity.py", exit_code=2
        )
        _set_stdin(monkeypatch)
        assert entry.main([str(repo)]) == 2

    def test_guard_paths_block_short_circuits_before_channel_guard_runs(
        self, tmp_path: Path, monkeypatch
    ):
        """If guard_paths.py blocks (non-zero), guard_channel_identity.py must
        NEVER run -- proven here by making the channel stub exit a DIFFERENT
        non-zero code; the returned code must be guard_paths' own (7), not
        the channel guard's (3), confirming the short-circuit."""
        repo = _make_repo(tmp_path, with_guard=True, guard_exit=7)
        _write_stub_hook(
            repo / ".agent" / "hooks" / "guard_channel_identity.py", exit_code=3
        )
        _set_stdin(monkeypatch)
        assert entry.main([str(repo)]) == 7

    def test_both_guards_pass_yields_zero(self, tmp_path: Path, monkeypatch):
        repo = _make_repo(tmp_path, with_guard=True, guard_exit=0)
        _write_stub_hook(
            repo / ".agent" / "hooks" / "guard_channel_identity.py", exit_code=0
        )
        _set_stdin(monkeypatch)
        assert entry.main([str(repo)]) == 0

    def test_resolve_via_motor_link_when_no_repo_own_copy(
        self, tmp_path: Path, monkeypatch
    ):
        """Same link-based resolution cascade as resolve_guard_paths: a
        destino without its own guard_channel_identity.py must still find it
        through motor_destination_link.json."""
        destino = tmp_path / "destino"
        motor = tmp_path / "motor"
        (destino / ".claude").mkdir(parents=True)
        (destino / ".agent" / "hooks").mkdir(parents=True)
        _write_stub_hook(destino / ".agent" / "hooks" / "guard_paths.py", exit_code=0)
        (destino / ".agent" / "config").mkdir(parents=True)
        (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
            json.dumps({"motor_root": str(motor)}), encoding="utf-8"
        )
        (motor / ".agent" / "hooks").mkdir(parents=True)
        _write_stub_hook(
            motor / ".agent" / "hooks" / "guard_channel_identity.py", exit_code=5
        )
        _set_stdin(monkeypatch)
        assert entry.main([str(destino)]) == 5


class TestCanonicalCommand:
    def test_command_references_entrypoint_and_fail_closed(self):
        cmd = entry.canonical_hook_command()
        assert "claude_guard_entry.py" in cmd
        assert "fail-closed" in cmd
        assert cmd.startswith('python -c "')


class TestCanonicalSessionStartCommand:
    """WOT-2026-058a: the SessionStart launcher is fail-OPEN by design,
    the ONLY exception to the fail-closed policy every other hook keeps.
    """

    def test_command_shape(self):
        cmd = entry.canonical_session_start_command()
        assert "session_start_hook.py" in cmd
        assert cmd.startswith('python -c "')
        # Must never carry the fail-closed vocabulary of the OTHER hooks.
        assert "fail-closed" not in cmd
        assert "HOOK INACTIVE" not in cmd

    def _run(self, cmd: str, cwd: Path, payload: bytes = b"{}"):
        import shlex
        import subprocess
        import sys

        code = shlex.split(cmd)[-1]
        return subprocess.run(
            [sys.executable, "-c", code],
            input=payload,
            cwd=str(cwd),
            capture_output=True,
            timeout=30,
        )

    def test_missing_target_degrades_to_zero_with_warning_payload(self, tmp_path: Path):
        """RUNS the real command: target ABSENT -> rc=0, schema-compliant
        warning JSON on stdout -- the behavioral core of WOT-2026-058a (the
        session must open, never block, when memory/hooks are missing in a
        new destino).
        """
        import json

        (tmp_path / ".claude").mkdir()
        (tmp_path / ".agent" / "hooks").mkdir(parents=True)
        cmd = entry.canonical_session_start_command()
        result = self._run(cmd, tmp_path)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        payload = json.loads(result.stdout.decode())
        hso = payload["hookSpecificOutput"]
        assert hso["hookEventName"] == "SessionStart"
        assert "session_start_hook.py" in hso["additionalContext"]
        assert (
            "python scripts/memory_context.py --bootstrap"
            not in hso["additionalContext"]
        )
        assert "systemMessage" in payload

    def test_missing_target_with_motor_link_mentions_absolute_memory_script(
        self, tmp_path: Path
    ):
        """A resolved motor link provides the executable manual bootstrap path."""
        import json

        destino = tmp_path / "destino"
        motor = tmp_path / "motor"
        (destino / ".claude").mkdir(parents=True)
        (destino / ".agent" / "hooks").mkdir(parents=True)
        (destino / ".agent" / "config").mkdir(parents=True)
        (motor / ".agent" / "hooks").mkdir(parents=True)
        memory_script = motor / "scripts" / "memory_context.py"
        memory_script.parent.mkdir(parents=True)
        memory_script.write_text("", encoding="utf-8")
        (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
            json.dumps({"motor_root": str(motor)}), encoding="utf-8"
        )

        cmd = entry.canonical_session_start_command()
        result = self._run(cmd, destino)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        payload = json.loads(result.stdout.decode())
        context = payload["hookSpecificOutput"]["additionalContext"]
        assert str(memory_script) in context
        assert "--bootstrap" in context

    def test_present_target_delegates_and_forwards_returncode(self, tmp_path: Path):
        """With the target PRESENT, the launcher must still delegate (not
        ALWAYS take the fail-open branch) -- distinguishes a real cascade
        from a stub that always prints the warning.
        """
        (tmp_path / ".claude").mkdir()
        hooks = tmp_path / ".agent" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "session_start_hook.py").write_text(
            "import sys; sys.stdin.buffer.read(); sys.exit(0)\n",
            encoding="utf-8",
        )
        cmd = entry.canonical_session_start_command()
        result = self._run(cmd, tmp_path)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        # The REAL hook ran (stub prints nothing), not the fallback warning.
        assert result.stdout == b""

    def test_present_target_ignores_corrupt_motor_link(self, tmp_path: Path):
        """A local hook must run even when the optional motor link is corrupt."""
        (tmp_path / ".claude").mkdir()
        hooks = tmp_path / ".agent" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "session_start_hook.py").write_text(
            "import sys; sys.stdin.buffer.read(); sys.exit(0)\n",
            encoding="utf-8",
        )
        config = tmp_path / ".agent" / "config"
        config.mkdir(parents=True)
        (config / "motor_destination_link.json").write_text(
            "{not json", encoding="utf-8"
        )

        cmd = entry.canonical_session_start_command()
        result = self._run(cmd, tmp_path)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert result.stdout == b""

    def test_resolves_via_motor_link_when_no_local_copy(self, tmp_path: Path):
        """Same resolution cascade as every other hook: a destino without
        its own copy still finds the motor's session_start_hook.py through
        motor_destination_link.json.
        """
        import json

        destino = tmp_path / "destino"
        motor = tmp_path / "motor"
        (destino / ".claude").mkdir(parents=True)
        (motor / ".agent" / "hooks").mkdir(parents=True)
        (motor / ".agent" / "hooks" / "session_start_hook.py").write_text(
            "import sys; sys.stdin.buffer.read(); sys.exit(0)\n",
            encoding="utf-8",
        )
        (destino / ".agent" / "config").mkdir(parents=True)
        (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
            json.dumps({"motor_root": str(motor)}), encoding="utf-8"
        )
        cmd = entry.canonical_session_start_command()
        result = self._run(cmd, destino)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert result.stdout == b""


class TestFilePathAwareRootSelection:
    """WOT-2026-038c: entry.py must retarget guard invocation by file_path,
    not blindly trust cwd-derived repo_root, while staying fail-closed
    against unauthorized/forged roots."""

    def test_cwd_destino_file_path_in_linked_motor_resolves_rc0(
        self, tmp_path: Path, monkeypatch
    ):
        """(a) cwd=workspace(destino) + file_path=real motor file -> rc0.

        Today (pre-fix) this scenario returns rc2 ("fuera del repo") because
        repo_root is derived purely from cwd/argv. The fix must re-target the
        guard invocation's cwd to the linked motor root when the payload's
        file_path lives there.
        """
        motor = _make_repo_with_recording_guard(tmp_path / "motor")
        destino = tmp_path / "destino"
        _link(destino, motor)
        (destino / ".claude").mkdir(parents=True, exist_ok=True)

        target_file = motor / "README.md"
        target_file.write_text("hello", encoding="utf-8")

        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {
                    "buffer": type(
                        "B",
                        (),
                        {"read": staticmethod(lambda: _payload(str(target_file)))},
                    )()
                },
            )(),
        )
        # No argv -> repo_root resolved purely from cwd, exactly like the
        # settings.json boot invocation (cwd=<cwd-root>, no argv).
        monkeypatch.chdir(destino)
        rc = entry.main([])
        assert rc == 0
        sentinel = motor / "_cwd_seen.txt"
        assert sentinel.exists(), (
            "guard_paths stub was never invoked with the motor as cwd"
        )
        assert Path(sentinel.read_text(encoding="utf-8")) == motor.resolve()

    def test_file_path_outside_all_roots_stays_blocked(
        self, tmp_path: Path, monkeypatch
    ):
        """(b) cwd=workspace + file_path totally unrelated -> stays rc2."""
        motor = _make_repo_with_recording_guard(tmp_path / "motor")
        destino = tmp_path / "destino"
        _link(destino, motor)
        (destino / ".claude").mkdir(parents=True, exist_ok=True)

        outside = tmp_path / "unrelated" / "x.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("nope", encoding="utf-8")

        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {
                    "buffer": type(
                        "B",
                        (),
                        {"read": staticmethod(lambda: _payload(str(outside)))},
                    )()
                },
            )(),
        )
        monkeypatch.chdir(destino)
        rc = entry.main([])
        assert rc == 2
        # No authorized root (destino nor motor) contains the unrelated path,
        # so entry.py must keep effective_root=destino (repo_root fallback).
        # destino has no own guard_paths.py, so resolve_guard_paths follows
        # the link to the motor's stub guard, invoked with cwd=destino (NOT
        # motor) -- the stub then rejects because the path isn't inside
        # cwd=destino, and the sentinel (written only inside the motor root)
        # never appears.
        assert not (motor / "_cwd_seen.txt").exists()

    def test_forged_marker_root_is_not_authorized(self, tmp_path: Path, monkeypatch):
        """(b') a fakeroot with a bogus .claude/.git (no matching link) must
        NOT become an authorized root -- guards against the nearest-marker
        forgery hole explicitly called out in WOT-2026-038c."""
        motor = _make_repo_with_recording_guard(tmp_path / "motor")
        destino = tmp_path / "destino"
        _link(destino, motor)
        (destino / ".claude").mkdir(parents=True, exist_ok=True)

        fakeroot = tmp_path / "fakeroot"
        (fakeroot / ".claude").mkdir(parents=True, exist_ok=True)
        (fakeroot / ".git").mkdir(parents=True, exist_ok=True)
        forged_file = fakeroot / "payload.py"
        forged_file.write_text("print('evil')", encoding="utf-8")

        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {
                    "buffer": type(
                        "B",
                        (),
                        {"read": staticmethod(lambda: _payload(str(forged_file)))},
                    )()
                },
            )(),
        )
        monkeypatch.chdir(destino)
        rc = entry.main([])
        assert rc == 2
        assert not (motor / "_cwd_seen.txt").exists()

    def test_bulk_payload_any_path_outside_roots_blocks_all(
        self, tmp_path: Path, monkeypatch
    ):
        """(d) bulk payload: one path inside the linked motor, one outside ->
        must still be rc2 (fail-closed for the WHOLE request), not just the
        first path validated."""
        motor = _make_repo_with_recording_guard(tmp_path / "motor")
        destino = tmp_path / "destino"
        _link(destino, motor)
        (destino / ".claude").mkdir(parents=True, exist_ok=True)

        good_file = motor / "README.md"
        good_file.write_text("hello", encoding="utf-8")
        outside = tmp_path / "unrelated" / "y.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("nope", encoding="utf-8")

        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {
                    "buffer": type(
                        "B",
                        (),
                        {
                            "read": staticmethod(
                                lambda: _payload(str(good_file), str(outside))
                            )
                        },
                    )()
                },
            )(),
        )
        monkeypatch.chdir(destino)
        rc = entry.main([])
        assert rc == 2
        # Proves the fix did NOT retarget cwd to the motor just because ONE
        # of the two paths matched it -- the bulk request as a whole must be
        # rejected, so the motor's recording guard must never have run.
        assert not (motor / "_cwd_seen.txt").exists()

    def test_bulk_payload_all_paths_in_motor_resolves_rc0(
        self, tmp_path: Path, monkeypatch
    ):
        """Bulk payload where ALL paths live in the linked motor -> rc0."""
        motor = _make_repo_with_recording_guard(tmp_path / "motor")
        destino = tmp_path / "destino"
        _link(destino, motor)
        (destino / ".claude").mkdir(parents=True, exist_ok=True)

        file_a = motor / "a.txt"
        file_b = motor / "b.txt"
        file_a.write_text("a", encoding="utf-8")
        file_b.write_text("b", encoding="utf-8")

        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {
                    "buffer": type(
                        "B",
                        (),
                        {
                            "read": staticmethod(
                                lambda: _payload(str(file_a), str(file_b))
                            )
                        },
                    )()
                },
            )(),
        )
        monkeypatch.chdir(destino)
        rc = entry.main([])
        assert rc == 0
        assert (motor / "_cwd_seen.txt").exists()

    def test_no_payload_paths_keeps_legacy_behavior(self, tmp_path: Path, monkeypatch):
        """A payload without any file_path-like key must behave exactly as
        before the fix: guard runs with cwd=repo_root, no root-widening
        logic engaged."""
        repo = _make_repo_with_recording_guard(tmp_path)
        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {"buffer": type("B", (), {"read": staticmethod(lambda: b"{}")})()},
            )(),
        )
        monkeypatch.chdir(repo)
        rc = entry.main([])
        assert rc == 0
        sentinel = repo / "_cwd_seen.txt"
        assert sentinel.exists()
        assert Path(sentinel.read_text(encoding="utf-8")) == repo.resolve()

    def test_cwd_motor_file_path_in_linked_destino_resolves_rc0(
        self, tmp_path: Path, monkeypatch
    ):
        """Inverse direction: cwd=motor + file_path=destino linked to it -> rc0.

        Exercises ``_destino_linked_to_motor`` inside ``_authorized_roots``
        (the branch where ``repo_root`` IS the motor and has no link of its
        own -- the link only lives in the destino, pointing back at this
        motor). The motor is the cwd-root (has its own recording guard); the
        destino only carries the link + a repo marker, no guard of its own,
        so a correctly selected root must resolve the guard via the motor
        (through ``resolve_guard_paths``' own link-follow) and run it with
        cwd=destino -- proven by the sentinel's recorded content (the
        subprocess's own ``Path.cwd()``), NOT the sentinel's fixed on-disk
        location (the stub script always writes to a path fixed at fixture
        creation time, under the motor, regardless of the invocation cwd).
        """
        motor = _make_repo_with_recording_guard(tmp_path / "motor")
        (motor / ".git").mkdir(parents=True, exist_ok=True)
        destino = tmp_path / "destino"
        _link(destino, motor)
        (destino / ".claude").mkdir(parents=True, exist_ok=True)

        target_file = destino / "work_plan.md"
        target_file.write_text("plan", encoding="utf-8")

        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {
                    "buffer": type(
                        "B",
                        (),
                        {"read": staticmethod(lambda: _payload(str(target_file)))},
                    )()
                },
            )(),
        )
        # No argv -> repo_root resolved purely from cwd=motor, exactly like
        # the settings.json boot invocation when Claude Code runs FROM the
        # motor and edits a file that lives in the linked destino.
        monkeypatch.chdir(motor)
        rc = entry.main([])
        assert rc == 0
        # The stub's sentinel path is fixed (under the motor) at fixture
        # creation time; what proves the SELECTED root is its CONTENT
        # (str(Path.cwd()) captured by the subprocess at run time).
        sentinel = motor / "_cwd_seen.txt"
        assert sentinel.exists(), "guard_paths stub was never invoked"
        assert Path(sentinel.read_text(encoding="utf-8")) == destino.resolve()

    def test_malformed_payload_falls_back_to_legacy_behavior(
        self, tmp_path: Path, monkeypatch
    ):
        """Malformed / path-less stdin must never crash main(): ``_payload_paths``
        returns [] and entry.py falls back to effective_root=repo_root, exactly
        as if no root-widening logic existed.

        Covers two malformed shapes in one test: invalid JSON (``b"{ not
        json"``) is exercised directly against ``_payload_paths`` (unit-level,
        since feeding literally malformed bytes as stdin would make ANY
        payload -- with or without file_path -- behave identically at the
        main() level, so the interesting behavioral assertion is the
        no-tool_input JSON payload run through main() end-to-end).
        """
        # Malformed JSON never raises and yields no paths.
        assert entry._payload_paths(b"{ not json") == []
        # Valid JSON without tool_input also yields no paths.
        assert entry._payload_paths(b'{"other_key": "value"}') == []
        # Valid JSON with tool_input but no path-bearing keys yields no paths.
        assert entry._payload_paths(json.dumps({"tool_input": {}}).encode()) == []

        repo = _make_repo_with_recording_guard(tmp_path)
        monkeypatch.setattr(
            "sys.stdin",
            type(
                "S",
                (),
                {
                    "buffer": type(
                        "B",
                        (),
                        {"read": staticmethod(lambda: b"{ not json")},
                    )()
                },
            )(),
        )
        monkeypatch.chdir(repo)
        # main() must not crash on malformed stdin; it falls back to
        # effective_root=repo_root and delegates to the guard as before.
        rc = entry.main([])
        assert rc == 0
        sentinel = repo / "_cwd_seen.txt"
        assert sentinel.exists()
        assert Path(sentinel.read_text(encoding="utf-8")) == repo.resolve()
