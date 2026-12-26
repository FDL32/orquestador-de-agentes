#!/usr/bin/env python3
"""Guard paths hook - profile-aware security guard for PreToolUse events."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import sys
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_ALLOWLIST: dict[str, list[str]] = {
    "write_roots": [],
    "blocked_command_patterns": [],
}

SECURITY_LOG_PATH: Path | None = None
SECURITY_LOG_RELATIVE_PATH = Path(".agent/runtime/security/guard_paths_blocks.jsonl")

SESSION_ID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

PROTECTED_PATH_PATTERNS = (
    r"privada",
    r"secrets?",
    r"credentials?",
    r"(^|/)\.git(/|$)",
    r"\.env",
    r"token",
    r"api[_-]key",
    r"password",
    r"bearer",
    r"(^|/)\.?(?:auth|oauth)(?:[0-9._-][^/]*|)(/|$)",
)

PROTECTED_FILENAMES = {
    ".env",
    ".env.local",
    ".env.production",
    "secrets.json",
    "credentials.json",
    ".authinfo",
}

PROTECTED_COMMAND_REFS = (
    r"\.env",
    r"secrets?",
    r"credentials?",
    r"token",
    r"api[_-]key",
    r"password",
    r"bearer",
    r"auth",
    r"sk-ant",
    r"sk-[a-z]",
)

DANGEROUS_COMMAND_PATTERNS = (
    r"rm\s+-rf\s+/",
    r"git\s+push\s+--force",
    r"git\s+reset\s+--hard",
    r"dd\s+if=",
    r"mkfs",
    r"fdisk",
    r"format",
    r"del\s+/f\s+/s\s+/q",
)


def _ensure_self_ignored(directory: Path) -> None:
    """Ensure the security log directory ignores its own generated files.

    Before: ``directory`` identifies the directory whose ``.gitignore`` must
    protect the local security log.
    During: reads and writes the ignore file as bytes, preserving all existing
    content and appending an exact ``*`` rule only when it is absent.
    After: the directory contains a ``.gitignore`` with an effective ``*``
    rule, or an I/O exception is propagated to the caller for containment.
    """
    ignore_path = directory / ".gitignore"
    if not ignore_path.exists():
        with ignore_path.open("ab") as handle:
            handle.write(b"*\n")
        return

    content = ignore_path.read_bytes()
    if any(line.rstrip() == b"*" for line in content.splitlines()):
        return
    suffix = b"*\n" if not content or content.endswith(b"\n") else b"\n*\n"
    with ignore_path.open("ab") as handle:
        handle.write(suffix)


def _log_security_event(
    event_type: str,
    path: str,
    reason: str,
    repo_root: Path | None = None,
) -> None:
    """Append one JSON security event without affecting the verdict.

    Before: receives the tool, optional raw payload path, blocking reason and
    the evaluated repository root.
    During: resolves the repository-local JSONL destination unless an explicit
    override is configured, then appends one ASCII JSON object.
    After: the event is appended when possible; every exception is suppressed
    so logging can never turn a block into a permission.
    """
    with suppress(Exception):
        if SECURITY_LOG_PATH is None:
            root = (repo_root or Path.cwd()).resolve()
            log_path = root / SECURITY_LOG_RELATIVE_PATH
            log_path.parent.mkdir(parents=True, exist_ok=True)
            _ensure_self_ignored(log_path.parent)
        else:
            log_path = SECURITY_LOG_PATH
            log_path.parent.mkdir(parents=True, exist_ok=True)

        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": event_type,
            "reason": reason,
        }
        if path:
            event["path"] = path
        with log_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(event) + "\n")


def _normalize(path: str) -> str:
    """Normalize path to lowercase with forward slashes."""
    return path.replace("\\", "/").lower()


def _read_json(path: Path) -> dict[str, object]:
    """Read and parse JSON file, returning empty dict on error."""
    with suppress(OSError, json.JSONDecodeError):
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _read_link_value(link: Path, key: str) -> str | None:
    """Read one string field of a ``motor_destination_link.json`` (WOT-2026-152c).

    Before: ``link`` is the full path of the link file (it may be absent, a
    directory, empty, truncated, BOM-prefixed or hold any JSON). This hook
    resolves the motor THROUGH the link, so it cannot import
    ``runtime.motor_link.read_motor_link`` (chicken-and-egg: a failed import
    here would be fail-open or a crash): this is a stdlib-only copy kept
    identical to the one in ``claude_guard_entry.py`` (a test compares both
    and ``read_motor_link``).
    During: one ``read_bytes`` and a ``utf-8-sig`` decode (the PowerShell 5.1
    BOM is tolerated) and ``json.loads``. Writes nothing.
    After: the value of ``key`` when the file holds a JSON object whose
    ``key`` is a non-empty string; ``None`` for EVERYTHING else (OS error,
    undecodable bytes, invalid or too deeply nested JSON, a root that is not
    an object, a missing, non-string or empty value). ``None`` means "do not
    widen the authorized roots" -- fail-closed, never raises.
    """
    try:
        data = json.loads(link.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _tool_paths(tool_call: dict[str, object]) -> list[str]:
    """Extract file paths from a tool call."""
    paths = []
    for key, value in tool_call.items():
        if (
            key in ("file_path", "path", "target_path", "new_path")
            and isinstance(value, str)
            and value
        ):
            paths.append(value)
    return paths


def _session_temp_base() -> Path | None:
    """Resolve the Windows LocalAppData Temp directory.

    Before: runs only on Windows and asks the shell for LocalAppData.
    During: releases the shell-owned path with ``CoTaskMemFree``.
    After: returns ``LocalAppData/Temp`` or ``None`` for every failure.
    """
    if sys.platform != "win32":
        return None

    ole32 = None
    path_pointer = None
    try:
        import ctypes

        class _Guid(ctypes.Structure):
            _fields_ = [
                ("data1", ctypes.c_ulong),
                ("data2", ctypes.c_ushort),
                ("data3", ctypes.c_ushort),
                ("data4", ctypes.c_ubyte * 8),
            ]

        known_folder = _Guid(
            0xF1B32785,
            0x6FBA,
            0x4FCF,
            (ctypes.c_ubyte * 8)(0x9D, 0x55, 0x7B, 0x8E, 0x7F, 0x15, 0x70, 0x91),
        )
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_Guid),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        path_pointer = ctypes.c_wchar_p()
        result = shell32.SHGetKnownFolderPath(
            ctypes.byref(known_folder), 0, None, ctypes.byref(path_pointer)
        )
        if result != 0 or not path_pointer.value:
            return None
        return Path(path_pointer.value) / "Temp"
    except Exception:
        return None
    finally:
        with suppress(Exception):
            if path_pointer is not None and path_pointer.value is not None:
                ole32.CoTaskMemFree(path_pointer)


def _component_lstat(path: Path) -> os.stat_result:
    """Read one path component without following links.

    Before: receives the component to inspect.
    During: calls ``os.lstat`` exactly once.
    After: returns the component metadata or propagates its I/O error.
    """
    return os.lstat(path)


def _is_link_component(path: Path) -> bool:
    """Detect symbolic links and Windows reparse-point components.

    Before: receives one component on the candidate traversal.
    During: inspects it with the replaceable lstat helper.
    After: returns whether it is link-like; a missing component is safe.
    """
    try:
        metadata = _component_lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(metadata, "st_file_attributes", 0) & reparse_point)


def _session_scratchpad_base(session_id: object, write_roots: object) -> Path | None:
    """Return the temporary root eligible for one session scratchpad.

    Before: receives the untrusted session id and configured write roots.
    During: validates the UUID and obtains the system Temp base safely.
    After: returns the base only for an empty write-root policy, else ``None``.
    """
    if not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
        return None
    if write_roots:
        return None
    try:
        return _session_temp_base()
    except Exception:
        return None


def _is_own_session_scratchpad(
    path: str,
    resolved: Path,
    session_id: object,
    write_roots: object,
) -> bool:
    """Check whether a resolved target is strictly inside its session scratchpad.

    Before: receives the raw requested path, its resolved form, session id and policy.
    During: validates components without following links before resolving the allowed folder.
    After: returns true only for a non-folder descendant of the session scratchpad.
    """
    try:
        base = _session_scratchpad_base(session_id, write_roots)
        if base is None:
            return False

        normalized = Path(os.path.abspath(path))
        try:
            relative = normalized.relative_to(base)
        except ValueError:
            try:
                relative = resolved.relative_to(base.resolve())
            except (OSError, ValueError):
                return False

        parts = relative.parts
        if len(parts) < 5:
            return False
        if (
            os.path.normcase(parts[0]) != os.path.normcase("claude")
            or os.path.normcase(parts[2]) != os.path.normcase(session_id)
            or os.path.normcase(parts[3]) != os.path.normcase("scratchpad")
        ):
            return False

        allowed = base / "claude" / parts[1] / session_id / "scratchpad"
        components = (
            base,
            base / "claude",
            base / "claude" / parts[1],
            base / "claude" / parts[1] / session_id,
            allowed,
        )
        if any(_is_link_component(component) for component in components):
            return False

        resolved_allowed = allowed.resolve()
        try:
            inside = resolved.relative_to(resolved_allowed)
        except (OSError, ValueError):
            return False
        return bool(inside.parts)
    except Exception:
        return False


def _is_within_repo(path_obj: Path, repo_root: Path) -> bool:
    try:
        path_obj.relative_to(repo_root)
        return True
    except ValueError:
        return False


def _has_repo_marker(candidate: Path) -> bool:
    """Check if a directory has a repo marker (``.claude`` or ``.git``).

    Same fail-closed criterion as ``resolve_repo_root`` in
    ``claude_guard_entry.py`` uses ``.claude`` for the first root; ``.git``
    covers repos without ``.claude`` (e.g. Codex/OpenCode backends).
    """
    return (candidate / ".claude").exists() or (candidate / ".git").exists()


def _resolve_destino_from_target(path_obj: Path, repo_root: Path) -> Path | None:
    """WOT-2026-020a: resolve a destino root from the target path's ancestors.

    Walks the target's ancestors looking for a ``motor_destination_link.json``
    whose ``motor_root`` resolves to ``repo_root`` -- the real topology where
    the link lives in the destino, not the motor. Fail-closed when the link is
    missing, malformed, points to a different motor, or the ancestor lacks a
    repo marker.
    """
    for ancestor in [path_obj, *path_obj.parents]:
        link = ancestor / ".agent" / "config" / "motor_destination_link.json"
        if not link.exists():
            continue
        motor_root_value = _read_link_value(link, "motor_root")
        if motor_root_value is None:
            return None
        try:
            linked_motor = Path(motor_root_value).resolve()
        except (OSError, ValueError):
            return None
        if linked_motor == repo_root and _has_repo_marker(ancestor):
            return ancestor
        return None
    return None


def _read_gitdir_pointer(
    git_marker: Path, anchor: Path, *, require_prefix: bool = True
) -> Path | None:
    """Parse a git pointer file, anchoring relative targets on ``anchor``.

    Before: ``git_marker`` is a git pointer FILE. The two pointer files of a
    worktree use DIFFERENT formats, verified on the real machine (2026-07-28):
    the worktree's own ``.git`` is ``gitdir: <path>``, while the registry's
    ``gitdir`` back-pointer is a BARE path with no prefix. ``require_prefix``
    selects the format; a fixture that writes the prefix on BOTH goes green
    without reproducing the machine.
    During: reads the file as UTF-8, takes the first non-empty line, strips the
    ``gitdir: `` prefix when required, and anchors relative targets on
    ``anchor`` (``git worktree add --relative-paths``, git 2.53, writes both
    pointers relative).
    After: returns the resolved target ``Path``; returns ``None`` on any I/O,
    Unicode, parse or resolution error -- fail-closed, never raises.
    """
    try:
        raw = git_marker.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    target = ""
    for line in raw.splitlines():
        if line.strip():
            target = line.strip()
            break
    if require_prefix:
        if not target.startswith("gitdir: "):
            return None
        target = target[len("gitdir: ") :].strip()
    elif target.startswith("gitdir:"):
        # Fail-closed: the back-pointer format is a BARE path. A prefixed value
        # here is malformed, not a lenient alternative.
        return None
    if not target:
        return None
    try:
        candidate = Path(target)
        if not candidate.is_absolute():
            candidate = anchor / candidate
        return candidate.resolve()
    except (OSError, ValueError):
        return None


def _resolve_motor_worktree(repo_root: Path, path_obj: Path) -> Path | None:
    """WOT-2026-042p Source 4: accept a worktree of the SAME repo as ``repo_root``.

    Before: ``path_obj`` is a target outside ``repo_root``; ``repo_root`` is the
    session root (itself possibly a worktree, e.g. the ``_dev`` motor worktree,
    whose ``.git`` is a FILE, while the canonical checkout's ``.git`` is a DIR).
    During: walks the target's ancestors and, for each candidate root, validates
    a full two-way binding WITHOUT invoking git (``guard_paths`` has zero
    ``subprocess`` usage; adding it would be a regression on a security
    surface): the candidate's ``.git`` must be a FILE pointing at
    ``<session_common>/worktrees/<name>``, that registry directory must exist,
    and its ``gitdir`` back-pointer must point back at the candidate's own
    ``.git``. Requiring ``gd.parent.name == "worktrees"`` plus
    ``gd.parent.parent == session_common`` rejects a NESTED fabricated registry
    (``worktrees/<real>/worktrees/pwned``), which a mere ``"worktrees" in
    gd.parts`` test accepts.
    After: returns the resolved candidate root, or ``None`` for an unrelated
    repo, a fabricated registry, a registry impersonating a real worktree name,
    a candidate whose ``.git`` is a DIRECTORY (the canonical checkout, which
    reaches the guard via ``_is_within_repo`` instead), or any I/O, Unicode,
    parse or resolution error -- fail-closed, never raises.
    """
    session_common = _resolve_git_common_dir(repo_root)
    if session_common is None:
        return None

    for candidate in [path_obj, *path_obj.parents]:
        if (candidate / ".git").is_file():
            # Only the NEAREST candidate carrying a worktree pointer is
            # considered: if it fails validation, do not keep walking up
            # looking for a permissive ancestor (fail-closed).
            return _validate_worktree_binding(candidate, session_common)
    return None


def _validate_worktree_binding(candidate: Path, session_common: Path) -> Path | None:
    """Validate the two-way ``.git`` binding of a single worktree candidate.

    Before: ``candidate/.git`` is a FILE; ``session_common`` is the resolved
    common dir of the session root.
    During: applies the hardened filters -- registry must be a DIRECT child of
    ``<session_common>/worktrees``, must exist as a directory, and its
    ``gitdir`` back-pointer (a BARE path) must resolve to ``candidate/.git``.
    After: returns ``candidate.resolve()`` when every filter passes, else
    ``None`` -- fail-closed, never raises.
    """
    git_marker = candidate / ".git"
    gd = _read_gitdir_pointer(git_marker, candidate)
    if gd is None or gd.parent.name != "worktrees" or not gd.is_dir():
        return None
    back_pointer_file = gd / "gitdir"
    if not back_pointer_file.is_file():
        return None
    back_pointer = _read_gitdir_pointer(back_pointer_file, gd, require_prefix=False)
    if back_pointer is None:
        return None
    try:
        if gd.parent.parent.resolve() != session_common:
            return None
        if back_pointer != git_marker.resolve():
            return None
        return candidate.resolve()
    except (OSError, ValueError):
        return None


def _resolve_git_common_dir(root: Path) -> Path | None:
    """Resolve the shared ``.git`` common dir of ``root``, without invoking git.

    Before: ``root`` is a repo root whose ``.git`` may be a DIRECTORY (canonical
    checkout) or a FILE (a worktree, e.g. the ``_dev`` motor worktree).
    During: a ``.git`` directory IS the common dir; a ``.git`` file points at
    ``<common>/worktrees/<name>``, so the common dir is its grandparent.
    After: returns the resolved common dir, or ``None`` on a missing marker,
    a malformed pointer or any resolution error -- fail-closed, never raises.
    """
    git_marker = root / ".git"
    if git_marker.is_dir():
        try:
            return git_marker.resolve()
        except (OSError, ValueError):
            return None
    if git_marker.is_file():
        gd = _read_gitdir_pointer(git_marker, root)
        if gd is None or gd.parent.name != "worktrees":
            return None
        try:
            return gd.parent.parent.resolve()
        except (OSError, ValueError):
            return None
    return None


def _resolve_destino_via_flight_registration(repo_root: Path) -> Path | None:
    """WOT-2026-531 Source 5: authorize D for a registered flight worktree.

    Before: ``repo_root`` is a motor worktree whose cwd-resolved root is NOT
    the destino and carries no ``motor_destination_link.json`` of its own
    (that is Sources 1-4's territory); it may still be a flight worktree of the
    SAME motor repo that a destino has registered.
    During: resolves this checkout's shared git common dir (same helper as
    ``_resolve_motor_worktree``), derives the principal checkout as its
    parent, and forward-resolves the paired destino through
    ``bus.paired_destination.resolve_paired_destination`` -- loaded via
    ``importlib`` (never ``subprocess``) to reuse the single hardened
    implementation of that matching rule instead of a third hand-copy.
    ``guard_model_level._flight_from_root(repo_root, honor_flight_dir_env=False)``
    then applies the EXACT
    SAME predicate ``guard_model_level`` itself uses to decide whether a
    dispatch from this worktree is a flight cell (its own branch named
    ``flight/<id>``, or a worktree registered ``implantacion``/``triaje``
    AND ``is_activa`` in that flight's ``session_registry.json``) -- no
    separate, potentially looser registration check is defined here.
    After: returns the resolved destino only when BOTH the topology
    forward-resolves it AND that predicate finds a flight; ``None`` on any
    I/O, import, JSON or resolution error, or when either step comes up empty
    -- fail-closed, never raises. Write authorization never depends on
    ``FLIGHT_DIR``; it uses only the real worktree topology.
    """
    common = _resolve_git_common_dir(repo_root)
    if common is None:
        return None
    try:
        principal = common.parent.resolve()
    except (OSError, ValueError):
        return None
    paired_module_path = principal / "bus" / "paired_destination.py"
    if not paired_module_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "paired_destination_topology_guard_paths", paired_module_path
        )
        if not spec or not spec.loader:
            return None
        paired_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(paired_module)
        destino = paired_module.resolve_paired_destination(principal)
    except (OSError, ImportError, AttributeError, TypeError, ValueError, SystemExit):
        return None
    if destino is None:
        return None
    flight_module_path = repo_root / ".agent" / "hooks" / "guard_model_level.py"
    if not flight_module_path.is_file():
        return None
    try:
        flight_spec = importlib.util.spec_from_file_location(
            "guard_model_level_topology_guard_paths", flight_module_path
        )
        if not flight_spec or not flight_spec.loader:
            return None
        flight_module = importlib.util.module_from_spec(flight_spec)
        flight_spec.loader.exec_module(flight_module)
        flight = flight_module._flight_from_root(repo_root, honor_flight_dir_env=False)
    except (OSError, ImportError, AttributeError, TypeError, ValueError, SystemExit):
        return None
    return (
        destino
        if flight is not None
        and ((destino / ".claude").exists() or (destino / ".git").exists())
        else None
    )


def _resolve_extra_root(repo_root: Path, path_obj: Path | None = None) -> Path | None:
    """Resolve a second valid root beyond ``repo_root``.

    Source 1: ``AGENT_PROJECT_ROOT`` env var (already-official orchestrator
    project root, set by entry points after parsing ``--project-root``).
    Source 2 (fallback, only if source 1 is unset/empty): ``destination_root``
    from ``<repo_root>/.agent/config/motor_destination_link.json`` -- same
    fail-safe read pattern as ``resolve_guard_paths`` in
    ``claude_guard_entry.py`` and ``motor_checkpoint.py::resolve_destino_root``.
    A self-pointing link (``destination_root == repo_root``, the real shape
    when ``repo_root`` already IS the destino rather than the motor) resolves
    to nothing NEW, so it is skipped and the chain falls through to Source
    3/4 instead of returning early with a no-op root -- without this, a
    destino session could never reach a sibling worktree of ITSELF, because
    its own link (which always names itself) would short-circuit before
    Source 4 is ever tried.
    Source 3 (WOT-2026-020a, fallback after source 2): walk the target path's
    ancestors looking for a ``motor_destination_link.json`` whose ``motor_root``
    resolves to ``repo_root`` -- the real topology where the link lives in the
    destino, not the motor. Fail-closed when the link is missing, malformed,
    points to a different motor, or the ancestor lacks a repo marker.
    Source 4 (WOT-2026-042p, fallback after source 3): a git worktree of the
    SAME repo as ``repo_root``, validated by a two-way ``.git`` binding read
    from disk without invoking git -- see ``_resolve_motor_worktree``. Unblocks
    flights declaring ``worktree_isolation.required``, which previously died on
    their first write and could only proceed by abusing ``AGENT_PROJECT_ROOT``
    (documented motor-wide for the repo_destino, not for a motor worktree).
    Source 5 (WOT-2026-531, fallback after source 4): when the target is not
    accepted through Sources 1-4, derive the principal checkout from the git
    common dir, forward-resolve its paired destino through
    ``bus.paired_destination``, and require the exact flight predicate from
    ``guard_model_level``. The destino link is never read here because it names
    the principal checkout, not this flight worktree.

    Returns ``None`` (fail-safe, never raises) when no source resolves,
    when the resolved value is malformed, when the resolved path does not
    exist on disk, or when the path lacks a repo marker (``.claude``/``.git``)
    -- WOT-2026-019h: fail-closed against arbitrary dirs widening the write
    surface beyond a known repo.
    """
    env_value = os.environ.get("AGENT_PROJECT_ROOT", "").strip()
    if env_value:
        try:
            candidate = Path(env_value).resolve()
        except (OSError, ValueError):
            return None
        if candidate.exists() and _has_repo_marker(candidate):
            return candidate
        return None

    link = repo_root / ".agent" / "config" / "motor_destination_link.json"
    destination_root = _read_link_value(link, "destination_root")
    if destination_root is not None:
        try:
            candidate = Path(destination_root).resolve()
        except (OSError, ValueError):
            candidate = None
        if (
            candidate is not None
            and candidate != repo_root
            and candidate.exists()
            and _has_repo_marker(candidate)
        ):
            return candidate

    if path_obj is not None:
        destino = _resolve_destino_from_target(path_obj, repo_root)
        if destino is not None:
            return destino
        motor_worktree = _resolve_motor_worktree(repo_root, path_obj)
        if motor_worktree is not None:
            return motor_worktree
        return _resolve_destino_via_flight_registration(repo_root)

    return None


def _matches_any_pattern(text: str, patterns: tuple[str, ...]) -> str | None:
    for pattern in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return pattern
    return None


def _is_allowed_write_root(
    path_obj: Path, repo_root: Path, write_roots: list[str]
) -> bool:
    return any(path_obj.is_relative_to(repo_root / root) for root in write_roots)


def _effective_root_for_path(
    path: str,
    path_obj: Path,
    repo_root: Path,
    allowlist: dict[str, list[str]],
    session_id: object,
) -> Path | None:
    """Resolve the root that authorizes a path, including one session grant.

    Before: receives the already resolved target and current authorization inputs.
    During: checks existing extra roots before the session scratchpad exception.
    After: returns the applicable root or ``None`` when the target is outside.
    """
    if _is_within_repo(path_obj, repo_root):
        return repo_root
    extra_root = _resolve_extra_root(repo_root, path_obj)
    if extra_root is not None and _is_within_repo(path_obj, extra_root):
        return extra_root
    write_roots = allowlist.get("write_roots", [])
    if _is_own_session_scratchpad(path, path_obj, session_id, write_roots):
        return repo_root
    return None


def _is_protected_path(
    path: str,
    allowlist: dict[str, list[str]],
    config: dict[str, object],
    repo_root: Path | None = None,
    session_id: object = None,
) -> tuple[bool, str]:
    """Check if a path is protected and should be blocked.

    Before: receives the path, policy, configuration and optional session id.
    During: evaluates repository roots, the session scratchpad and protections.
    After: returns the existing block reason or permission for the full request.
    """
    try:
        path_obj = Path(path).resolve()
    except (OSError, ValueError) as e:
        return True, f"path invalido: {e}"

    if repo_root is None:
        try:
            repo_root = Path(os.getcwd()).resolve()
        except (OSError, ValueError):
            return True, "directorio actual no accesible"
    else:
        try:
            repo_root = repo_root.resolve()
        except (OSError, ValueError):
            return True, "directorio actual no accesible"

    effective_root = _effective_root_for_path(
        path, path_obj, repo_root, allowlist, session_id
    )
    if effective_root is None:
        return True, "fuera del repo"

    filename = path_obj.name.lower()
    if filename in PROTECTED_FILENAMES:
        return True, f"archivo protegido: {filename}"

    path_str = _normalize(str(path_obj))
    declared_patterns = allowlist.get("protected_path_patterns", [])
    all_patterns = PROTECTED_PATH_PATTERNS + tuple(declared_patterns)
    pattern = _matches_any_pattern(path_str, all_patterns)
    if pattern:
        return True, f"ruta protegida por patron: {pattern}"

    write_roots = allowlist.get("write_roots", [])
    if write_roots and not _is_allowed_write_root(
        path_obj, effective_root, write_roots
    ):
        return True, f"fuera de write_roots permitidos: {write_roots}"

    return False, ""


def _is_blocked_command(command: str, config: dict[str, object]) -> tuple[bool, str]:
    """Check if a command is blocked."""
    if not command or not isinstance(command, str):
        return True, "comando vacio o invalido"

    if re.search(r"\.\./|\.\.\\", command):
        return True, "path traversal detectado"

    ref = _matches_any_pattern(command, PROTECTED_COMMAND_REFS)
    if ref:
        return True, f"referencia a datos sensibles: {ref}"

    pattern = _matches_any_pattern(command, DANGEROUS_COMMAND_PATTERNS)
    if pattern:
        return True, f"comando destructivo bloqueado: {pattern}"

    blocked_patterns = config.get("blocked_command_patterns", [])
    if isinstance(blocked_patterns, list):
        for pattern in blocked_patterns:
            if isinstance(pattern, str) and re.search(pattern, command):
                return True, f"comando bloqueado por configuracion: {pattern}"

    return False, ""


def _allowed_roots_hint(repo_root: Path | None) -> str:
    """Compose the authorized-root suffix for an outside-repo denial.

    Before: receives the root used for the current evaluation and may inspect
    the configured project or flight topology.
    During: resolves at most one additional authorized root, respecting the
    environment-variable fail-closed behavior of ``_resolve_extra_root``.
    After: returns the exact human-readable authorized-roots suffix.
    """
    evaluated_root = (repo_root or Path.cwd()).resolve()
    second_root = _resolve_extra_root(evaluated_root)
    if second_root is None and not os.environ.get("AGENT_PROJECT_ROOT", "").strip():
        second_root = _resolve_destino_via_flight_registration(evaluated_root)

    roots = [evaluated_root]
    if second_root is not None and second_root != evaluated_root:
        roots.append(second_root)
    return "; raices autorizadas (entre otras): " + ", ".join(
        str(root) for root in roots
    )


def _deny(
    data: object,
    reason: str,
    repo_root: Path | None,
    path: str = "",
    session_id: object = None,
    write_roots: object = None,
) -> tuple[int, str]:
    """Return a block verdict and best-effort security evidence.

    Before: receives the already-decided blocking reason, payload and optional
    raw path; no permission decision is made by logging or message formatting.
    During: composes the outside-root hint under exception protection and
    records the event through the logger's independent exception boundary.
    After: always returns ``(2, message)`` with the original blocking reason.
    """
    message = f"guard_paths: {reason}"
    if reason == "fuera del repo":
        with suppress(Exception):
            message += _allowed_roots_hint(repo_root)
        with suppress(Exception):
            if _session_scratchpad_base(session_id, write_roots) is not None:
                message += "; tambien la carpeta scratchpad de esta sesion"

    tool = data.get("tool_name") if isinstance(data, dict) else None
    herramienta = tool if isinstance(tool, str) else ""
    _log_security_event(herramienta, path, reason, repo_root)
    return 2, message


def evaluate_tool_request(
    data: dict[str, object],
    config: dict[str, object],
    repo_root: Path | None = None,
) -> tuple[int, str | None]:
    """Evaluate a PreToolUse payload in-process.

    Before: receives the payload, guard configuration and evaluated repository
    root.
    During: validates the selected profile, then evaluates paths and commands
    while preserving each blocking reason before emitting evidence.
    After: returns zero for an allowed request or routes every block through
    ``_deny`` with return code two.
    """
    profile_name = config.get("strictness_profile")
    profiles = config.get("profiles")

    if profile_name is not None and profiles is not None:
        profile_config = profiles.get(profile_name)
        if not isinstance(profile_config, dict):
            return _deny(
                data,
                f"perfil '{profile_name}' no encontrado en profiles - config invalida",
                repo_root,
            )
    else:
        profile_config = {}

    allowlist = {
        "write_roots": profile_config.get("write_roots", []),
        "blocked_command_patterns": profile_config.get("blocked_command_patterns", []),
        "protected_path_patterns": profile_config.get("protected_path_patterns", []),
    }
    session_id = data.get("session_id")

    tool_input = data.get("tool_input", {})
    if isinstance(tool_input, dict):
        for key in ("file_path", "path", "target_path", "new_path"):
            value = tool_input.get(key)
            if value is not None and not isinstance(value, str):
                return _deny(
                    data,
                    f"no se entiende la entrada: la clave {key} no es texto",
                    repo_root,
                )
        for path in _tool_paths(tool_input):
            blocked, reason = _is_protected_path(
                path,
                allowlist,
                config,
                repo_root=repo_root,
                session_id=session_id,
            )
            if blocked:
                return _deny(
                    data,
                    reason,
                    repo_root,
                    path,
                    session_id=session_id,
                    write_roots=allowlist.get("write_roots", []),
                )

        command = tool_input.get("command", "")
        if command:
            blocked, reason = _is_blocked_command(command, allowlist)
            if blocked:
                return _deny(data, reason, repo_root)

    return 0, None


def main() -> int:
    """Run the hook protocol on stdin and return its process status.

    Before: receives one JSON PreToolUse payload from standard input.
    During: loads the configured profile and evaluates it against the cwd.
    After: prints a blocking reason to stderr and returns zero or two.
    """
    try:
        data = json.loads(sys.stdin.read())
    except (ValueError, RecursionError):
        exit_code, reason = _deny(
            None,
            "no se entiende la entrada: no se lee como JSON",
            Path.cwd(),
        )
        print(reason, file=sys.stderr)
        return exit_code

    if not isinstance(data, dict):
        exit_code, reason = _deny(
            None,
            "no se entiende la entrada: no es un objeto",
            Path.cwd(),
        )
        print(reason, file=sys.stderr)
        return exit_code
    if "tool_input" in data and not isinstance(data["tool_input"], dict):
        exit_code, reason = _deny(
            data,
            "no se entiende la entrada: tool_input no es un objeto",
            Path.cwd(),
        )
        print(reason, file=sys.stderr)
        return exit_code

    _config_override = os.environ.get("GUARD_PATHS_CONFIG")
    config_path = (
        Path(_config_override)
        if _config_override
        else Path(__file__).resolve().parent.parent / "config" / "agents.json"
    )
    config = _read_json(config_path)

    exit_code, reason = evaluate_tool_request(data, config, repo_root=Path.cwd())
    if exit_code != 0 and reason:
        print(reason, file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
