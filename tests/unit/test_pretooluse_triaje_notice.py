"""Tests for the PreToolUse triaje notice boundary.

Before: the hook is exercised through its production subprocess boundary.
During: canonical cases use synthetic registries and provider logs, while an
opt-in tripwire preserves the live provider-log format check.
After: the active coordinator emits one informational context and every other
case remains silent and successful.
"""

import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
SETTINGS = REPO_ROOT / ".claude" / "settings.json"
REAL_REGISTRY = (
    Path(r"C:\Users\fdl\Proyectos_Python\orquestador_de_agentes_workspace")
    / ".agent"
    / "runtime"
    / "flight"
    / "vuelo-20261026b"
    / "session_registry.json"
)
SYNTHETIC_ACTIVE_CODE = "CO-SYNTH-ACTIVE"
SYNTHETIC_ACTIVE_THREAD = "mcp:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SYNTHETIC_SESSION_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
SYNTHETIC_IM_SESSION_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
SYNTHETIC_SETTLED_SESSION_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
SYNTHETIC_UNREGISTERED_THREAD = "mcp:eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


def _hook_path() -> Path:
    """Resolve the hook, retaining a test-only seam for mutation copies.

    Before: normal tests must execute the repository hook.
    During: PRETOOLUSE_TRIAJE_HOOK may point at a copied mutant only.
    After: returns the selected subprocess entrypoint without changing runtime
        hook discovery.
    """
    return Path(
        os.environ.get(
            "PRETOOLUSE_TRIAJE_HOOK",
            REPO_ROOT / ".agent" / "hooks" / "pretooluse_triaje_notice.py",
        )
    )


def _load_hook_module(path: Path | None = None):
    """Import the hook under a path-unique name for localization assertions.

    Before: the hook ships as a standalone script, not an importable module.
    During: an importlib spec loads ``path`` (default ``_hook_path()``) under a
        name derived from its resolved path so mutation runs never share a
        stale cache entry.
    After: the freshly executed module is returned for direct function checks.
    """
    path = _hook_path() if path is None else path
    name = f"pretooluse_triaje_notice_{abs(hash(str(path.resolve())))}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SESSION_ID_FIELD_RE = re.compile(r'"session_id"\s*:\s*"([^"\\]+)"', re.IGNORECASE)
_REPO_HOOK = REPO_ROOT / ".agent" / "hooks" / "pretooluse_triaje_notice.py"


def _derive_active_session_id() -> tuple[str | None, str]:
    """Derive the Claude session id of the ACTIVE coordinator from live state.

    Before: ``REAL_REGISTRY`` names the active orquestadora thread
        (``orquestador_activo``, role orquestadora, status ACTIVA); the hook
        resolves a session id to a thread by reading the first 8 KB of the
        thread's own provider log. The REPOSITORY hook is used here, never the
        mutation seam, so a mutant cannot change which cases run.
    During: reads the head of the active thread's log, extracts only structured
        ``"session_id"`` fields (allowing JSON whitespace), and returns the
        first value that the hook's own ``_thread_for_session`` maps back to
        that thread. UUIDs in log headers are deliberately ignored.
    After: returns ``(session_id, "")`` or ``(None, reason)`` with reason one of
        ``no-registry``, ``no-active-coordinator``, ``no-log`` or
        ``log-format-unresolved`` (the log exists but no UUID in its head
        resolves: the undocumented format changed) or ``derivation-error``
        (any unexpected exception: reported, never silently skipped).
    """
    if not REAL_REGISTRY.is_file():
        return None, "no-registry"
    try:
        hook = _load_hook_module(_REPO_HOOK)
        registry = json.loads(REAL_REGISTRY.read_text(encoding="utf-8-sig"))
        active = registry.get("orquestador_activo")
        threads = [
            session["threadId"]
            for session in registry["sessions"]
            if session.get("code") == active
            and session.get("role") == "orquestadora"
            and isinstance(session.get("status"), str)
            and hook.ACTIVE_PREFIX.match(session["status"])
            and isinstance(session.get("threadId"), str)
        ]
        if not threads:
            return None, "no-active-coordinator"
        log_dir = Path.home() / ".t3" / "userdata" / "logs" / "provider"
        saw_log = False
        for thread in threads:
            uuid_ = thread.removeprefix("mcp:")
            log = log_dir / f"events.mcp-{uuid_}.log"
            if not log.is_file():
                continue
            saw_log = True
            with log.open("rb") as handle:
                head = handle.read(8192).decode("utf-8", "ignore")
            for candidate in dict.fromkeys(_SESSION_ID_FIELD_RE.findall(head)):
                resolved = hook._thread_for_session(candidate)
                if resolved is not None and hook._same_thread(thread, resolved):
                    return candidate, ""
        return None, ("log-format-unresolved" if saw_log else "no-log")
    except Exception:  # an unexpected failure must stay LOUD, never a skip
        return None, "derivation-error"


_SKIPPABLE_REASONS = ("no-registry", "no-active-coordinator", "no-log")
needs_live_tripwire = pytest.mark.skipif(
    os.environ.get("TRIAJE_LIVE_TRIPWIRE") != "1",
    reason="live provider-log tripwire requires TRIAJE_LIVE_TRIPWIRE=1",
)


def _env(*, userprofile: Path | None = None) -> dict[str, str]:
    """Return the minimum real environment required by the subprocess.

    Before: the parent process may contain unrelated local variables.
    During: removes the three forbidden topology/discriminator variables and
        forces UTF-8 output.
    After: returns a clean environment without inventing session metadata; an
        optional synthetic ``USERPROFILE`` redirects ``Path.home()`` only in
        the hook subprocess.
    """
    env = os.environ.copy()
    for key in ("T3_THREAD_ID", "FLIGHT_DIR", "AGENT_PROJECT_ROOT"):
        env.pop(key, None)
    if userprofile is not None:
        env["USERPROFILE"] = str(userprofile)
        env["HOME"] = str(userprofile)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _run(
    payload: dict | str,
    *,
    cwd: Path = REPO_ROOT,
    userprofile: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute the hook through the production subprocess boundary."""
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        [sys.executable, str(_hook_path())],
        input=raw,
        text=True,
        capture_output=True,
        cwd=cwd,
        env=_env(userprofile=userprofile),
        check=False,
    )


def _event(
    session_id: str,
    tool_input: object,
    tool_name: str = "Agent",
    cwd: Path = REPO_ROOT,
) -> dict:
    """Build a measured Claude Code PreToolUse-shaped event."""
    return {
        "cwd": str(cwd),
        "session_id": session_id,
        "tool_name": tool_name,
        "tool_input": tool_input,
    }


def _output(result: subprocess.CompletedProcess[str]) -> dict:
    """Parse and return the hook-specific output from a successful firing."""
    assert result.returncode == 0
    assert result.stderr == ""
    data = json.loads(result.stdout)
    return data["hookSpecificOutput"]


def _notice_entry() -> dict:
    """Return the sole new PreToolUse entry for the three supported tools."""
    settings = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
    matches = [
        entry
        for entry in settings["hooks"]["PreToolUse"]
        if set(str(entry.get("matcher", "")).split("|"))
        >= {"Agent", "Task", "mcp__t3-code__delegate_task"}
        and "pretooluse_triaje_notice.py" in json.dumps(entry)
    ]
    assert len(matches) == 1
    return matches[0]


def _first_command(entry: dict) -> str:
    """Extract the command hook used by the settings anti-inertia test."""
    hooks = [hook for hook in entry["hooks"] if hook.get("type") == "command"]
    assert len(hooks) == 1
    return hooks[0]["command"]


def test_m02_synthetic_registry_and_outside_project_silence(tmp_path):
    """The hook localizes a synthetic registry from project cwd alone.

    Before: a throwaway project contains a valid sessions list and the
        subprocess environment contains no topology discriminator variables.
    During: the hook discovers the synthetic registry from ``cwd``; the same
        session and synthetic provider log are then submitted from an outside
        directory with no project marker.
    After: the in-project registry is located and the outside invocation is
        silent with zero exit status.
    """
    active = _synthetic_active_entry()
    project, home = _synthetic_project_with_log(
        tmp_path, [active], SYNTHETIC_ACTIVE_CODE
    )
    hook = _load_hook_module()
    root = hook._find_project_root(project)
    assert hook._registry_candidates(root)
    located = hook._load_registry(root)
    assert isinstance(located, dict)
    assert located["sessions"]

    outside_dir = Path(r"C:\Temp") / f"triaje-outside-{tmp_path.name}"
    outside_dir.mkdir(parents=True)
    try:
        outside = _run(
            _event(
                SYNTHETIC_SESSION_ID,
                {"prompt": "triaje del backlog"},
                cwd=outside_dir,
            ),
            cwd=outside_dir,
            userprofile=home,
        )
        assert (outside.returncode, outside.stdout, outside.stderr) == (0, "", "")
        outside_root = hook._find_project_root(outside_dir)
        assert not hook._registry_candidates(outside_root)
    finally:
        shutil.rmtree(outside_dir)


@pytest.mark.parametrize(
    ("session_id", "fixture_name", "fires"),
    [
        (SYNTHETIC_SESSION_ID, "incident_prompt.txt", True),
        (SYNTHETIC_IM_SESSION_ID, "incident_prompt.txt", False),
        (SYNTHETIC_SETTLED_SESSION_ID, "incident_prompt.txt", False),
        (SYNTHETIC_SESSION_ID, "neg_agent_only_triaje.txt", False),
        (SYNTHETIC_SESSION_ID, "neg_delegate_only_tickets.txt", False),
        (SYNTHETIC_SESSION_ID, "neg_incident_lens_review.txt", False),
        (SYNTHETIC_SESSION_ID, "neg_task_only_backlog.txt", False),
    ],
)
def test_m03_registry_discriminator_and_fixture_patterns(
    tmp_path, session_id, fixture_name, fires
):
    """Apply the full discriminator to synthetic sessions and five fixtures."""
    project, home = _synthetic_project_with_log(
        tmp_path,
        [_synthetic_active_entry()],
        SYNTHETIC_ACTIVE_CODE,
    )
    fixture = (
        REPO_ROOT / "tests" / "fixtures" / "pretooluse_triaje_notice" / fixture_name
    )
    prompt = fixture.read_text(encoding="utf-8")
    result = _run(
        _event(session_id, {"prompt": prompt}, cwd=project),
        userprofile=home,
    )
    if fires:
        output = _output(result)
        assert output["hookEventName"] == "PreToolUse"
        assert output["additionalContext"]
        assert "WOT-2026-176e" in output["additionalContext"]
    else:
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.eval
@needs_live_tripwire
def test_m03_real_session_id_is_the_log_format_tripwire():
    """The live structured session id tripwires provider-log format drift.

    This is deliberately opt-in because it reads live flight state and must
    never run in the mandatory suite. Set ``TRIAJE_LIVE_TRIPWIRE=1`` to run it;
    no-registry/no-active/no-log conditions remain skips, but
    ``log-format-unresolved`` and ``derivation-error`` stay loud. With the
    current hook this test may be red when run deliberately against a live
    session because that known production defect is outside this ticket.
    """
    session_id, reason = _derive_active_session_id()
    if reason in _SKIPPABLE_REASONS:
        pytest.skip(f"live tripwire is not measurable ({reason})")
    assert reason not in (
        "log-format-unresolved",
        "derivation-error",
    ), (
        "cannot derive the active coordinator's session id "
        f"({reason}): the provider-log format the hook relies on "
        "changed, or the derivation itself failed"
    )
    assert session_id is not None
    result = _run(_event(session_id, {"prompt": "triaje del backlog"}))
    assert _output(result)["additionalContext"]


def test_m04_malformed_stdin_is_fully_fail_open():
    """Unreadable stdin exits successfully with both output streams empty."""
    result = _run("not-json")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_m04_hook_source_has_no_blocking_contract_tokens():
    """The source cannot accidentally advertise a blocking decision contract."""
    source = _hook_path().read_text(encoding="utf-8")
    assert source.lower().count("deny") == 0
    assert source.count("permissionDecision") == 0
    assert source.lower().count("exit 2") == 0
    assert source.lower().count("exit(2)") == 0


def test_m05_settings_has_one_entry_and_literal_command_fires(tmp_path):
    """The literal tracked wrapper must reach the hook end to end."""
    project, home = _synthetic_project_with_log(
        tmp_path,
        [_synthetic_active_entry()],
        SYNTHETIC_ACTIVE_CODE,
    )
    entry = _notice_entry()
    command = _first_command(entry)
    assert entry["matcher"] == "Agent|Task|mcp__t3-code__delegate_task"
    payload = json.dumps(
        _event(
            SYNTHETIC_SESSION_ID,
            {
                "prompt": (
                    REPO_ROOT
                    / "tests"
                    / "fixtures"
                    / "pretooluse_triaje_notice"
                    / "incident_prompt.txt"
                ).read_text(encoding="utf-8")
            },
            cwd=project,
        )
    )
    result = subprocess.run(  # noqa: S602 - literal settings command is production path
        command,
        shell=True,
        cwd=REPO_ROOT,
        input=payload,
        text=True,
        capture_output=True,
        env=_env(userprofile=home),
        check=False,
    )
    assert (result.returncode, result.stderr) == (0, "")
    assert json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


def test_m05_pretooluse_delta_is_exactly_one():
    """Settings add exactly one PreToolUse entry to the committed baseline.

    Before: ``HEAD`` holds the two legacy entries while the worktree carries
        the new notice entry: the temporal delta of exactly +1 is only
        meaningful while that commit has not been made yet.
    During: once an entry referencing ``pretooluse_triaje_notice`` is already
        in ``HEAD`` (post-commit operator runs, every CI run on a clone, which
        only ever sees committed state) the invariant is satisfied by history
        and the test skips instead of failing a permanent delta of zero.
    After: pre-commit it still asserts delta == 1 with the legacy prefix intact.
    """
    baseline = json.loads(
        subprocess.run(
            ["git", "show", "HEAD:.claude/settings.json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    current = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
    old = baseline["hooks"]["PreToolUse"]
    new = current["hooks"]["PreToolUse"]
    committed = [
        entry for entry in old if "pretooluse_triaje_notice" in json.dumps(entry)
    ]
    if committed:
        pytest.skip(
            "notice entry already committed: delta==1 is a pre-commit "
            "invariant (WOT-2026-176e)"
        )
    assert len(new) == len(old) + 1
    assert new[:-1] == old


def _tmp_project(tmp_path: Path, sessions: list[dict], active_code: str) -> Path:
    """Build a throwaway project whose flight registry holds ``sessions``.

    Before: the m-03 control needs a registry the hook locates from payload
        cwd alone, without fabricating any environment variable.
    During: a ``.claude`` marker and ``.agent/runtime/flight/vuelo-test/
        session_registry.json`` are written under ``tmp_path`` with the given
        sessions and ``orquestador_activo``.
    After: the temp project root is returned to be used as the event cwd.
    """
    (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
    flight = tmp_path / ".agent" / "runtime" / "flight" / "vuelo-test"
    flight.mkdir(parents=True, exist_ok=True)
    (flight / "session_registry.json").write_text(
        json.dumps({"sessions": sessions, "orquestador_activo": active_code}),
        encoding="utf-8",
    )
    return tmp_path


def _synthetic_active_entry() -> dict:
    """Return the stable active coordinator entry used by hermetic tests.

    Before: canonical cases need a coordinator identity independent of live
        flight state.
    During: a fixed code, thread, role, and ACTIVA status are assembled.
    After: callers receive a fresh dictionary safe to mutate per case.
    """
    return {
        "code": SYNTHETIC_ACTIVE_CODE,
        "role": "orquestadora",
        "threadId": SYNTHETIC_ACTIVE_THREAD,
        "status": "ACTIVA (synthetic)",
    }


def _write_provider_log(userprofile: Path, thread_id: str, session_id: str) -> Path:
    """Write one synthetic provider log for the hook's home-based resolver.

    Before: ``userprofile`` is an isolated home and ``thread_id`` is a valid
        legacy UUID or launch MCP thread identifier.
    During: the log uses the production ``events.mcp-<uuid>.log`` or
        ``events.mcp-launch-<hash>.log`` name and a structured ``session_id``
        field.
    After: the log path is returned and its session id is proven inside the
        hook's first-8192-byte read window.
    """
    log_dir = userprofile / ".t3" / "userdata" / "logs" / "provider"
    log_dir.mkdir(parents=True, exist_ok=True)
    uuid_ = thread_id.removeprefix("mcp:")
    if uuid_.startswith("launch:"):
        uuid_ = uuid_.replace("launch:", "launch-", 1)
    log = log_dir / f"events.mcp-{uuid_}.log"
    log.write_text(json.dumps({"session_id": session_id}), encoding="utf-8")
    assert session_id.encode() in log.read_bytes()[:8192], (
        "the hook resolves only the provider log's first 8192 bytes"
    )
    return log


def _synthetic_project_with_log(
    tmp_path: Path,
    sessions: list[dict],
    active_code: str,
    *,
    log_thread: str = SYNTHETIC_ACTIVE_THREAD,
    session_id: str = SYNTHETIC_SESSION_ID,
) -> tuple[Path, Path]:
    """Build a synthetic registry and matching synthetic provider home.

    Before: a test supplies only synthetic registry sessions and the thread
        whose provider log should resolve the calling session.
    During: the project is discovered through ``cwd`` and the provider log is
        discovered through the subprocess ``USERPROFILE``.
    After: returns ``(project_root, userprofile)`` with no live state touched.
    """
    project = _tmp_project(tmp_path / "project", sessions, active_code)
    userprofile = tmp_path / "home"
    _write_provider_log(userprofile, log_thread, session_id)
    return project, userprofile


def test_k01_mcp_log_name_matches_launch_hash(tmp_path, monkeypatch):
    """The MCP log pattern recognizes a launch hash with exactly 64 hex chars.

    Before: the hook pattern only recognizes the legacy UUID-shaped suffix.
    During: a synthetic home is installed so this direct pattern assertion
        remains hermetic even though the case does not need filesystem state.
    After: the complete ``launch-<hash>`` capture is returned.
    """
    hook = _load_hook_module()
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: tmp_path))
    hash_ = "a" * 64

    match = hook.MCP_LOG_NAME.search(f"events.mcp-launch-{hash_}.log")

    assert match is not None
    assert match.group(1) == f"launch-{hash_}"


def test_k02_mcp_log_name_preserves_uuid_format(tmp_path, monkeypatch):
    """The MCP log pattern keeps matching the legacy UUID format unchanged.

    Before: adding launch-log support must not narrow the existing UUID form.
    During: a synthetic home is installed to keep the direct pattern case
        isolated from the real provider-log directory.
    After: the full legacy UUID remains the first capture group.
    """
    hook = _load_hook_module()
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: tmp_path))
    uuid_ = "9c2d5a5d-01b3-480c-90be-dc72d94930f7"

    match = hook.MCP_LOG_NAME.search(f"events.mcp-{uuid_}.log")

    assert match is not None
    assert match.group(1) == uuid_


def test_k03_thread_probe_normalizes_launch_hash_to_colon(tmp_path, monkeypatch):
    """A launch log resolves to the registry's colon-separated thread id.

    Before: a synthetic launch log contains the requested structured session
        id in an isolated provider-log directory.
    During: the real resolver scans that log after ``Path.home`` is redirected.
    After: the returned thread id is exactly ``mcp:launch:<hash>``.
    """
    hook = _load_hook_module()
    hash_ = "0123456789abcdef" * 4
    home = tmp_path / "home"
    log_dir = home / ".t3" / "userdata" / "logs" / "provider"
    log_dir.mkdir(parents=True)
    log = log_dir / f"events.mcp-launch-{hash_}.log"
    log.write_text(json.dumps({"session_id": SYNTHETIC_SESSION_ID}), encoding="utf-8")
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    assert hook._thread_for_session(SYNTHETIC_SESSION_ID) == f"mcp:launch:{hash_}"


def test_k04_thread_probe_groups_rotated_launch_segments(tmp_path, monkeypatch):
    """A rotated launch log segment resolves through its unrotated base name.

    Before: the base launch log exists and its ``.1`` segment alone carries
        the structured session id.
    During: the resolver groups the numeric rotation with the base log and
        scans the isolated provider-log directory.
    After: the base launch thread id is returned in registry format.
    """
    hook = _load_hook_module()
    hash_ = "fedcba9876543210" * 4
    home = tmp_path / "home"
    log_dir = home / ".t3" / "userdata" / "logs" / "provider"
    log_dir.mkdir(parents=True)
    base = log_dir / f"events.mcp-launch-{hash_}.log"
    base.write_bytes(b"")
    rotated = log_dir / f"events.mcp-launch-{hash_}.log.1"
    rotated.write_text(
        json.dumps({"session_id": SYNTHETIC_SESSION_ID}), encoding="utf-8"
    )
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    assert hook._thread_for_session(SYNTHETIC_SESSION_ID) == f"mcp:launch:{hash_}"


def test_k05_should_notice_matches_active_launch_thread(tmp_path, monkeypatch):
    """The end-to-end predicate fires for an active launch-backed coordinator.

    Before: a synthetic registry and provider log share a launch hash, with an
        active orquestadora entry and a known triaje prompt.
    During: ``_should_notice`` resolves the session through the redirected
        provider home and evaluates the production discriminator.
    After: the informational predicate returns true.
    """
    hook = _load_hook_module()
    hash_ = "abcdef0123456789" * 4
    launch_thread = f"mcp:launch:{hash_}"
    active = _synthetic_active_entry()
    active["threadId"] = launch_thread
    project, home = _synthetic_project_with_log(
        tmp_path, [active], SYNTHETIC_ACTIVE_CODE, log_thread=launch_thread
    )
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    assert hook._should_notice(
        _event(
            SYNTHETIC_SESSION_ID,
            {"prompt": "triaje del backlog"},
            cwd=project,
        )
    )


def test_k06_should_notice_preserves_uuid_thread_matching(tmp_path, monkeypatch):
    """The end-to-end predicate still fires for a legacy UUID-backed thread.

    Before: a synthetic registry and provider log use the pre-existing UUID
        thread representation and the same known triaje prompt.
    During: the full predicate resolves the synthetic provider log under a
        redirected home and compares the unchanged UUID thread id.
    After: the informational predicate returns true as it did before launch
        support was added.
    """
    hook = _load_hook_module()
    project, home = _synthetic_project_with_log(
        tmp_path,
        [_synthetic_active_entry()],
        SYNTHETIC_ACTIVE_CODE,
    )
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    assert hook._should_notice(
        _event(
            SYNTHETIC_SESSION_ID,
            {"prompt": "triaje del backlog"},
            cwd=project,
        )
    )


def test_m02_registry_change_rejects_previous_session_in_same_test(
    tmp_path,
):
    """A live registry change is observed by two successive hook invocations.

    Before: the synthetic registry marks the old coordinator active and the
        provider log resolves the shared input session to its thread.
    During: the first invocation fires, then only ``orquestador_activo`` is
        changed to a different synthetic coordinator before the same payload
        is submitted again. The provider log is named ``events.mcp-<uuid>.log``
        and the session id is asserted within the hook's first-8192-byte probe.
    After: the first invocation has informational context and the second is
        fully silent, proving the hook re-reads live identity on each call.
    """
    old_code = "CO-SYNTH-OLD"
    new_code = "CO-SYNTH-NEW"
    old_thread = "mcp:11111111-1111-4111-8111-111111111111"
    new_thread = "mcp:22222222-2222-4222-8222-222222222222"
    session_id = "33333333-3333-4333-8333-333333333333"
    project = _tmp_project(
        tmp_path / "project",
        [
            {
                "code": old_code,
                "role": "orquestadora",
                "threadId": old_thread,
                "status": "ACTIVA (synthetic)",
            },
            {
                "code": new_code,
                "role": "orquestadora",
                "threadId": new_thread,
                "status": "ACTIVA (synthetic)",
            },
        ],
        old_code,
    )
    home = tmp_path / "home"
    log = _write_provider_log(home, old_thread, session_id)
    assert session_id.encode() in log.read_bytes()[:8192]  # hook probe limit

    event = _event(
        session_id,
        {"prompt": "triaje del backlog"},
        cwd=project,
    )
    first = _run(event, userprofile=home)
    assert _output(first)["additionalContext"]

    registry_path = (
        project
        / ".agent"
        / "runtime"
        / "flight"
        / "vuelo-test"
        / "session_registry.json"
    )
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry["orquestador_activo"] = new_code
    registry_path.write_text(json.dumps(registry), encoding="utf-8")

    second = _run(event, userprofile=home)
    assert (second.returncode, second.stdout, second.stderr) == (0, "", "")


def test_m03_control_registry_without_calling_session_stays_silent(tmp_path):
    """DoD control: a located registry lacking the calling session never notices.

    Before: the synthetic provider log resolves the calling session to a
        thread absent from the synthetic registry.
    During: the full hook runs with payload cwd on the temp project and the
        synthetic session id, using a redirected synthetic provider home.
    After: stdout, stderr and return code stay (0, "", ""): no entry, no notice.
    """
    project, home = _synthetic_project_with_log(
        tmp_path,
        [
            {
                "code": "XX-0",
                "role": "orquestadora",
                "threadId": "mcp:00000000-0000-4000-8000-000000000000",
                "status": "ACTIVA (synthetic)",
            }
        ],
        "XX-0",
        log_thread=SYNTHETIC_UNREGISTERED_THREAD,
    )
    result = _run(
        _event(SYNTHETIC_SESSION_ID, {"prompt": "triaje del backlog"}, cwd=project),
        userprofile=home,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize(
    ("mutation", "fires"),
    [
        ({}, True),
        ({"role": "implantacion"}, False),
        ({"status": "SETTLED (superseded)"}, False),
    ],
)
def test_m03_role_and_status_clauses_via_synthetic_registry(tmp_path, mutation, fires):
    """The active entry's role and ACTIVA border are independent discriminator clauses.

    Before: a fixed synthetic active entry is copied and mutated per case
        (role mismatch, non-ACTIVA status, or unmodified positive control).
    During: the hook resolves the synthetic calling session to that thread and
        runs the full predicate against the temp registry from payload cwd.
    After: only the unmodified entry notices; role and status mutations stay
        silent with (0, "", "").
    """
    anchor = _synthetic_active_entry()
    entry = dict(anchor)
    entry.update(mutation)
    project, home = _synthetic_project_with_log(
        tmp_path,
        [entry],
        str(anchor["code"]),
    )
    prompt = (
        REPO_ROOT
        / "tests"
        / "fixtures"
        / "pretooluse_triaje_notice"
        / "incident_prompt.txt"
    ).read_text(encoding="utf-8")
    result = _run(
        _event(SYNTHETIC_SESSION_ID, {"prompt": prompt}, cwd=project),
        userprofile=home,
    )
    if fires:
        output = _output(result)
        assert "WOT-2026-176e" in output["additionalContext"]
    else:
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_m02_recursive_string_pattern_is_casefolded(tmp_path):
    """The positive pattern may be split across nested keys and values."""
    project, home = _synthetic_project_with_log(
        tmp_path,
        [_synthetic_active_entry()],
        SYNTHETIC_ACTIVE_CODE,
    )
    result = _run(
        _event(
            SYNTHETIC_SESSION_ID,
            {"TRIAJE": {"nested": ["preparar", {"kind": "TICKETS"}]}},
            "mcp__t3-code__delegate_task",
            cwd=project,
        ),
        userprofile=home,
    )
    assert _output(result)["additionalContext"]


def _write_base_provider_log(
    userprofile: Path, uuid_: str, content: bytes = b""
) -> Path:
    """Create a present base log for direct bounded-probe tests."""
    log_dir = userprofile / ".t3" / "userdata" / "logs" / "provider"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = log_dir / f"events.mcp-{uuid_}.log"
    log.write_bytes(content)
    return log


def test_g01_thread_probe_includes_rotated_segments(tmp_path, monkeypatch):
    """A session id in a numeric rotation resolves its base MCP thread."""
    hook = _load_hook_module()
    uuid_ = "12345678-1234-4123-8123-123456789012"
    home = tmp_path / "home"
    _write_base_provider_log(home, uuid_)
    rotated = (
        home / ".t3" / "userdata" / "logs" / "provider" / (f"events.mcp-{uuid_}.log.1")
    )
    rotated.write_text(
        json.dumps({"session_id": SYNTHETIC_SESSION_ID}), encoding="utf-8"
    )
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    assert hook._thread_for_session(SYNTHETIC_SESSION_ID) == f"mcp:{uuid_}"


def test_g02_thread_probe_matches_structured_session_field_only(tmp_path, monkeypatch):
    """A raw UUID in another event cannot select the wrong thread."""
    hook = _load_hook_module()
    wrong_uuid = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
    right_uuid = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
    home = tmp_path / "home"
    wrong = _write_base_provider_log(
        home,
        wrong_uuid,
        json.dumps({"payload": f"foreign session {SYNTHETIC_SESSION_ID}"}).encode(),
    )
    right = _write_base_provider_log(
        home,
        right_uuid,
        json.dumps({"session_id": SYNTHETIC_SESSION_ID}).encode(),
    )
    now = right.stat().st_mtime
    os.utime(wrong, (now + 2, now + 2))
    os.utime(right, (now + 1, now + 1))
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    assert hook._thread_for_session(SYNTHETIC_SESSION_ID) == f"mcp:{right_uuid}"


def test_g03_thread_probe_normalizes_rotated_name_to_base_uuid(tmp_path, monkeypatch):
    """A complete base-plus-rotation fixture returns no rotation suffix."""
    hook = _load_hook_module()
    uuid_ = "cccccccc-3333-4333-8333-cccccccccccc"
    home = tmp_path / "home"
    _write_base_provider_log(home, uuid_)
    rotated = (
        home / ".t3" / "userdata" / "logs" / "provider" / (f"events.mcp-{uuid_}.log.1")
    )
    rotated.write_text(
        '{ "session_id" : "' + SYNTHETIC_SESSION_ID + '" }', encoding="utf-8"
    )
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    assert hook._thread_for_session(SYNTHETIC_SESSION_ID) == f"mcp:{uuid_}"


@pytest.mark.parametrize("case", ["boundary", "deep", "budget"])
def test_g04_thread_probe_reads_backwards_with_overlap_and_budget(
    tmp_path, monkeypatch, case
):
    """The probe finds reachable matches and respects the budget otherwise.

    "boundary" and "deep" each place the marker within the 2 MiB window read
    from the end and must resolve; "budget" places it OUTSIDE that window (near
    the start of a >5 MiB file) and must NOT resolve, proving the budget is a
    real stop condition and not just an unreachable ceiling (WOT-2026-176g P28:
    a mutant widening the budget to 100 MiB left the prior "deep"/"budget" pair
    both green because they shared the same in-budget fixture).
    """
    hook = _load_hook_module()
    uuid_ = "dddddddd-4444-4444-8444-dddddddddddd"
    home = tmp_path / "home"
    log = _write_base_provider_log(home, uuid_)
    block = 64 * 1024
    marker = b'{"session_id":"' + SYNTHETIC_SESSION_ID.encode() + b'"}'
    expect_match = True
    if case == "boundary":
        payload = bytearray(b"x" * (block * 2 + 128))
        boundary = block + 128
        start = boundary - (len(marker) // 2)
        payload[start : start + len(marker)] = marker
    elif case == "deep":
        total_size = 5 * 1024 * 1024 + 128
        payload = bytearray(b"x" * total_size)
        payload[total_size - 1_500_000 : total_size - 1_500_000 + len(marker)] = marker
    else:
        total_size = 5 * 1024 * 1024 + 128
        payload = bytearray(b"x" * total_size)
        payload[100 : 100 + len(marker)] = marker
        expect_match = False
    log.write_bytes(payload)

    counters = {"read": 0, "seek": []}
    original_open = hook.Path.open

    class CountingHandle:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *args):
            return self._handle.__exit__(*args)

        def read(self, size=-1):
            data = self._handle.read(size)
            counters["read"] += len(data)
            return data

        def seek(self, offset, whence=0):
            counters["seek"].append((offset, whence))
            return self._handle.seek(offset, whence)

    def counting_open(path, *args, **kwargs):
        return CountingHandle(original_open(path, *args, **kwargs))

    monkeypatch.setattr(hook.Path, "open", counting_open)
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))

    result = hook._thread_for_session(SYNTHETIC_SESSION_ID)
    if expect_match:
        assert result == f"mcp:{uuid_}"
    else:
        assert result is None
    assert counters["read"] <= 2 * 1024 * 1024
    assert counters["read"] < len(payload)
    assert any(whence == os.SEEK_END for _, whence in counters["seek"])


def test_g05_main_match_emits_only_additional_context(tmp_path):
    """A valid match emits exactly the informational hook payload."""
    project, home = _synthetic_project_with_log(
        tmp_path, [_synthetic_active_entry()], SYNTHETIC_ACTIVE_CODE
    )
    result = _run(
        _event(SYNTHETIC_SESSION_ID, {"prompt": "triaje del backlog"}, cwd=project),
        userprofile=home,
    )
    assert (result.returncode, result.stderr) == (0, "")
    payload = json.loads(result.stdout)
    assert set(payload) == {"hookSpecificOutput"}
    output = payload["hookSpecificOutput"]
    assert set(output) == {"hookEventName", "additionalContext"}
    assert output["hookEventName"] == "PreToolUse"
    assert output["additionalContext"]


def test_g05_main_internal_error_stays_silent_and_successful(monkeypatch):
    """An internal predicate error remains fail-open at the main boundary."""
    hook = _load_hook_module()

    def raise_internal_error(_payload):
        raise RuntimeError("synthetic registry failure")

    monkeypatch.setattr(hook, "_should_notice", raise_internal_error)
    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(hook.sys, "stdout", stdout)
    monkeypatch.setattr(hook.sys, "stderr", stderr)

    assert hook._main() == 0
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == ""
