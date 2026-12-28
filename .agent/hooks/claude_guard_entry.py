"""Canonical Claude PreToolUse guard entrypoint (WOT-2026-003c).

The tracked ``.claude/settings.json`` write-gating hook must invoke EXACTLY
``canonical_hook_command()`` -- a fixed bootstrap that locates this script (the
repo's own copy, or the motor's via ``motor_destination_link.json`` for a
host-extends destino) and runs it with ``cwd=<repo_root>``. Keeping the hook
command fixed lets the portability gate validate it STATICALLY instead of
executing an arbitrary shell string from the very file it audits.

This entrypoint then:
- resolves ``repo_root`` (nearest ``.claude`` ancestor),
- locates the canonical ``guard_paths.py`` (repo-own, or motor via link),
- runs it with ``cwd=repo_root`` so guard_paths evaluates the correct root,
- and FAILS CLOSED (exit 2, actionable message) when the guard cannot be
  resolved -- never a silent ``exit 0`` (no false green).

Before: the hook payload (Claude tool_use JSON) arrives on stdin.
During: pure resolution + a single subprocess to guard_paths; no mutation here.
After: exits with guard_paths' return code, or 2 when the guard is unavailable.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path


try:
    import pretooluse_memory_admit_notice as _memory_notice
except Exception:
    _memory_notice = None


_FAIL_CLOSED_MSG = (
    "SECURITY HOOK INACTIVE: guard_paths.py could not be resolved "
    "(repo guard or motor link missing); write blocked (fail-closed). "
    "Recovery: run install --sync from repo_motor with --project-root <repo_destino>."
)


def resolve_repo_root(start: str | None = None) -> Path:
    """Nearest ancestor containing ``.claude`` (the project being edited)."""
    base = Path(start or ".").resolve()
    for candidate in [base, *base.parents]:
        if (candidate / ".claude").exists():
            return candidate
    return base


def _read_link_value(link: Path, key: str) -> str | None:
    """Read one string field of a ``motor_destination_link.json`` (WOT-2026-152c).

    Before: ``link`` is the full path of the link file (it may be absent, a
    directory, empty, truncated, BOM-prefixed or hold any JSON). This entry
    resolves the motor THROUGH the link, so it cannot import
    ``runtime.motor_link.read_motor_link`` (chicken-and-egg: a failed import
    here would be fail-open or a crash): this is a stdlib-only copy kept
    identical to the one in ``guard_paths.py`` (a test compares both and
    ``read_motor_link``).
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


def resolve_guard_paths(repo_root: Path) -> Path | None:
    """Locate the canonical guard_paths.py: repo-own first, then motor via link.

    Returns None (caller fails closed) when neither resolves or the link is
    malformed -- the guard must never be assumed present.
    """
    own = repo_root / ".agent" / "hooks" / "guard_paths.py"
    if own.exists():
        return own
    link = repo_root / ".agent" / "config" / "motor_destination_link.json"
    if link.exists():
        motor_root_value = _read_link_value(link, "motor_root")
        if motor_root_value is None:
            return None
        motor_root = Path(motor_root_value)
        cand = motor_root / ".agent" / "hooks" / "guard_paths.py"
        if cand.exists():
            return cand
    return None


def resolve_guard_channel_identity(repo_root: Path) -> Path | None:
    """Locate guard_channel_identity.py: repo-own first, then motor via link.

    WOT-2026-089x: same resolution cascade as ``resolve_guard_paths``, but for
    a SECOND, independent-domain guard (channel-identity form-check, not
    path/command security). Unlike ``resolve_guard_paths``, an unresolved
    result here is NOT a fail-closed condition for the caller -- this guard is
    additive (detects a form collision in a specific channel-file convention)
    and its absence must never block an otherwise-authorized write. Returns
    None when neither the repo-own copy nor the motor-linked copy exists, or
    the link is malformed.
    """
    own = repo_root / ".agent" / "hooks" / "guard_channel_identity.py"
    if own.exists():
        return own
    link = repo_root / ".agent" / "config" / "motor_destination_link.json"
    if link.exists():
        motor_root_value = _read_link_value(link, "motor_root")
        if motor_root_value is None:
            return None
        motor_root = Path(motor_root_value)
        cand = motor_root / ".agent" / "hooks" / "guard_channel_identity.py"
        if cand.exists():
            return cand
    return None


def _payload_paths(data: bytes) -> list[str]:
    """Extract candidate file paths from a raw PreToolUse payload.

    Mirrors ``guard_paths._tool_paths``'s key criterion (``file_path``,
    ``path``, ``target_path``, ``new_path`` under ``tool_input``) without
    importing ``guard_paths`` -- this runs BEFORE the guard is resolved, so it
    must stay a pure data-shape read, never a security decision. Returns an
    empty list (never raises) on any malformed/missing payload.
    """
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return []
    if not isinstance(parsed, dict):
        return []
    tool_input = parsed.get("tool_input", {})
    if not isinstance(tool_input, dict):
        return []
    paths = []
    for key, value in tool_input.items():
        if (
            key in ("file_path", "path", "target_path", "new_path")
            and isinstance(value, str)
            and value
        ):
            paths.append(value)
    return paths


def _linked_root(repo_root: Path) -> Path | None:
    """Resolve the other authorized root linked to ``repo_root``, if any.

    Direction 1 (repo_root is a destino): read its own
    ``motor_destination_link.json`` and return ``motor_root``.
    Direction 2 (repo_root is the motor): the link lives only in a destino,
    never in the motor itself, so walk no further than checking whether the
    caller already knows a destino -- this function only covers direction 1.
    Direction 2 is resolved separately in ``_authorized_roots`` by asking each
    payload path's own ancestors (the same fail-closed pattern as
    ``guard_paths._resolve_destino_from_target``), since the motor has no
    link file to read outward from.

    Returns ``None`` (never raises) when the link is absent or malformed.
    """
    link = repo_root / ".agent" / "config" / "motor_destination_link.json"
    if not link.exists():
        return None
    motor_root_value = _read_link_value(link, "motor_root")
    if motor_root_value is None:
        return None
    try:
        return Path(motor_root_value).resolve()
    except (OSError, ValueError):
        return None


def _destino_linked_to_motor(path_obj: Path, motor_root: Path) -> Path | None:
    """WOT-2026-038c: find a destino root, ancestor of ``path_obj``, linked to ``motor_root``.

    Same fail-closed walk as ``guard_paths._resolve_destino_from_target``:
    only an ancestor of the TARGET path that carries a
    ``motor_destination_link.json`` whose ``motor_root`` resolves to this
    motor -- AND that itself has a repo marker (``.claude``/``.git``) -- is
    accepted. A directory with a forged ``.claude``/``.git`` but no matching
    link is rejected; an unrelated link (pointing to a different motor) is
    rejected too. Never returns an unvetted/arbitrary directory.
    """
    for ancestor in [path_obj, *path_obj.parents]:
        link = ancestor / ".agent" / "config" / "motor_destination_link.json"
        if not link.exists():
            continue
        linked_motor_value = _read_link_value(link, "motor_root")
        if linked_motor_value is None:
            return None
        try:
            linked_motor = Path(linked_motor_value).resolve()
        except (OSError, ValueError):
            return None
        if linked_motor == motor_root and (
            (ancestor / ".claude").exists() or (ancestor / ".git").exists()
        ):
            return ancestor
        return None
    return None


def _resolve_destino_via_flight_registration(repo_root: Path) -> Path | None:  # noqa: C901
    """WOT-2026-531 Source 5: authorize D for a registered flight worktree.

    Mirrors ``guard_paths._resolve_destino_via_flight_registration`` (kept as
    an independent copy, like every other topology helper duplicated between
    these two hooks): ``repo_root`` may be a flight worktree whose own
    ``motor_destination_link.json`` does not exist (only D has one), so
    direction 1 (``_linked_root``) and the payload-path walk of
    ``_destino_linked_to_motor`` both come up empty. This source instead
    resolves the shared git common dir of ``repo_root`` -- via the canonical
    ``guard_paths.py`` located by ``resolve_guard_paths`` -- derives the
    principal checkout as its parent, forward-resolves the paired destino
    through ``bus.paired_destination.resolve_paired_destination`` (loaded via
    ``importlib``, reusing the single hardened implementation rather than a
    third hand-copy), and applies the EXACT SAME predicate
    ``guard_model_level`` itself uses for a flight cell, with the real
    topology and ``honor_flight_dir_env=False`` -- so a worktree that is not a
    registered ``implantacion``/``triaje`` cell (or whose session has settled)
    is not authorized here either. The ``FLIGHT_DIR`` shortcut still applies
    in ``guard_model_level.py``'s own model-level domain, but never to this
    write authorization path.
    Returns ``None`` (never raises) on any I/O, import, JSON or resolution
    error, or when the canonical guard, the common dir, the destino, or the
    flight do not resolve -- fail-closed.
    """
    guard_paths_file = resolve_guard_paths(repo_root)
    if guard_paths_file is None:
        return None
    try:
        guard_spec = importlib.util.spec_from_file_location(
            "guard_paths_topology_entry", guard_paths_file
        )
        if not guard_spec or not guard_spec.loader:
            return None
        guard_paths_module = importlib.util.module_from_spec(guard_spec)
        guard_spec.loader.exec_module(guard_paths_module)
        common = guard_paths_module._resolve_git_common_dir(repo_root)
    except (OSError, ImportError, AttributeError, TypeError, ValueError, SystemExit):
        return None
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
        paired_spec = importlib.util.spec_from_file_location(
            "paired_destination_topology_entry", paired_module_path
        )
        if not paired_spec or not paired_spec.loader:
            return None
        paired_module = importlib.util.module_from_spec(paired_spec)
        paired_spec.loader.exec_module(paired_module)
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
            "guard_model_level_topology_entry", flight_module_path
        )
        if not flight_spec or not flight_spec.loader:
            return None
        flight_module = importlib.util.module_from_spec(flight_spec)
        flight_spec.loader.exec_module(flight_module)
        flight = flight_module._flight_from_root(repo_root, honor_flight_dir_env=False)
    except (OSError, ImportError, AttributeError, TypeError, ValueError, SystemExit):
        return None
    return destino if flight is not None else None


def _authorized_roots(repo_root: Path, payload_paths: list[str]) -> list[Path]:
    """Build the set of authorized roots for this invocation.

    R1: ``repo_root`` itself (today's only root).
    R2: the linked root in EITHER direction --
        - if ``repo_root`` is a destino, its own link names the motor;
        - if ``repo_root`` is the motor (no link of its own), each payload
          path's ancestors are searched for a destino whose link points back
          at this motor (WOT-2026-038c).
    R3 (WOT-2026-531): a flight worktree can forward-resolve its paired
        destino through the principal checkout and the shared paired-destination
        resolver, but only when ``guard_model_level._flight_from_root`` confirms
        the same active flight predicate; the destino's link is not read here
        because it names the principal checkout, not this worktree.
    Only roots with a repo marker and a verifiable link are included --
    never an arbitrary nearest-marker directory (that would let a forged
    ``.claude``/``.git`` widen the write surface).
    """
    roots = [repo_root]
    linked = _linked_root(repo_root)
    if linked is not None and (
        (linked / ".claude").exists() or (linked / ".git").exists()
    ):
        roots.append(linked)
    for raw in payload_paths:
        try:
            candidate_path = Path(raw).resolve()
        except (OSError, ValueError):
            continue
        destino = _destino_linked_to_motor(candidate_path, repo_root)
        if destino is not None and destino not in roots:
            roots.append(destino)
    topology_destino = _resolve_destino_via_flight_registration(repo_root)
    if (
        topology_destino is not None
        and topology_destino not in roots
        and (
            (topology_destino / ".claude").exists()
            or (topology_destino / ".git").exists()
        )
    ):
        roots.append(topology_destino)
    return roots


def _select_root_for_paths(roots: list[Path], payload_paths: list[str]) -> Path | None:
    """Return the FIRST authorized root that contains ALL payload paths.

    Fail-closed semantics for bulk payloads (WOT-2026-038c): if any path in
    the payload falls outside every authorized root, no single root can
    honestly claim to cover the whole request, so the caller must fall back
    to the original (unauthorized-widening) root and let ``guard_paths``
    reject it. Returns ``None`` when there are no payload paths (nothing to
    resolve) or no root covers all of them.
    """
    if not payload_paths:
        return None
    try:
        resolved = [Path(raw).resolve() for raw in payload_paths]
    except (OSError, ValueError):
        return None
    for root in roots:
        if all(_path_is_within(p, root) for p in resolved):
            return root
    return None


def _path_is_within(path_obj: Path, root: Path) -> bool:
    try:
        path_obj.relative_to(root)
        return True
    except ValueError:
        return False


#: Hook scripts live under one of these two package dirs, relative to the root.
_HOOK_PARENTS: dict[str, tuple[str, ...]] = {
    "agent_hooks": ("'.agent'", "'hooks'"),
    "scripts": ("'scripts'",),
}


def canonical_command_for(script: str, parent: str = "agent_hooks") -> str:
    """The exact command a tracked ``.claude/settings.json`` hook must use.

    WOT-2026-042d: single source of truth for ALL hook commands, not only the
    ``PreToolUse`` write guard. Before this generalization, five of the six
    commands resolved the motor by GUESSING directory names
    (``cands=[root/'orquestador_de_agentes'/..., root/..., root/'agent_system'/...]``)
    and exited 0 when every guess missed -- a hook that cannot fail red is not
    a hook.

    Before: ``script`` is a hook filename (e.g. ``native_stop_hook.py``) and
    ``parent`` selects its package dir (``agent_hooks`` -> ``.agent/hooks``,
    ``scripts`` -> ``scripts``).
    During: builds the same two-step cascade the write guard already used --
    (i) the script under the walk-up root, (ii) failing that, the
    ``motor_root`` from ``motor_destination_link.json``. The link is an
    artifact of the DESTINO, never of the motor, so it is strictly a FALLBACK:
    in the motor branch (i) always wins and the link is never consulted.
    After: returns the command string. The command it builds exits non-zero
    with a diagnostic on stderr when the target cannot be resolved -- never a
    silent ``exit 0``.

    Raises ``KeyError`` for an unknown ``parent`` (fail-closed: an unmapped
    package dir must not silently degrade to a guessed path).
    """
    segments = "/".join(_HOOK_PARENTS[parent])
    boot = (
        "import sys,json,subprocess; from pathlib import Path; "
        "r=next((p for p in [Path('.').resolve()]+list(Path('.').resolve().parents) "
        "if (p/'.claude').exists()),Path('.').resolve()); "
        f"e=r/{segments}/'{script}'; "
        "l=r/'.agent'/'config'/'motor_destination_link.json'; "
        "e=e if e.exists() else ((Path(json.loads(l.read_text(encoding='utf-8-sig'))['motor_root'])"
        f"/{segments}/'{script}') if l.exists() else e); "
        "sys.exit(subprocess.run([sys.executable,str(e)],input=sys.stdin.buffer.read(),"
        "cwd=str(r)).returncode) if e.exists() else "
        f"(sys.stderr.write('HOOK INACTIVE: {script} not found; "
        "hook failed (fail-closed).'),sys.exit(2))"
    )
    return 'python -c "' + boot + '"'


def canonical_hook_command() -> str:
    """The exact command the ``PreToolUse`` write guard must use.

    Kept as the named entry point for the write guard specifically; the general
    generator is ``canonical_command_for``. The write guard carries its own
    ``SECURITY HOOK INACTIVE`` wording because a missing WRITE guard is a
    security failure, not merely an inert hook.
    """
    boot = (
        "import sys,json,subprocess; from pathlib import Path; "
        "r=next((p for p in [Path('.').resolve()]+list(Path('.').resolve().parents) "
        "if (p/'.claude').exists()),Path('.').resolve()); "
        "e=r/'.agent'/'hooks'/'claude_guard_entry.py'; "
        "l=r/'.agent'/'config'/'motor_destination_link.json'; "
        "e=e if e.exists() else ((Path(json.loads(l.read_text(encoding='utf-8-sig'))['motor_root'])"
        "/'.agent'/'hooks'/'claude_guard_entry.py') if l.exists() else e); "
        "sys.exit(subprocess.run([sys.executable,str(e)],input=sys.stdin.buffer.read(),"
        "cwd=str(r)).returncode) if e.exists() else "
        "(sys.stderr.write('SECURITY HOOK INACTIVE: claude_guard_entry.py not found; "
        "write blocked (fail-closed).'),sys.exit(2))"
    )
    return 'python -c "' + boot + '"'


def canonical_session_start_command() -> str:
    """The exact command the ``SessionStart`` hook must use (fail-OPEN by design, WOT-2026-058a).

    User decision 2026-10-25, OVERRIDING ``canonical_command_for``'s fail-closed policy for THIS
    hook ONLY: ``SessionStart`` injects memory CONTEXT (a read concern, never a write), and a new
    destino missing ``session_start_hook.py`` (and its motor link) is the exact "destino nuevo sin
    hooks copiados" scenario the ticket names -- not a security failure that must block the whole
    session from opening. ALL OTHER hook launchers (the write guard via ``canonical_hook_command``,
    and every other event resolved by ``canonical_command_for`` -- ``PostToolUse``, ``PreCompact``,
    ``Stop``, ``SubagentStop``) are UNCHANGED and remain fail-CLOSED; this is a dedicated function,
    not a branch of the generic generator, precisely so a future hook cannot inherit fail-open by
    accident via a shared code path.

    Before: the tracked ``.claude/settings.json``'s ``SessionStart`` hook entry; no argv, stdin
    carries the SessionStart payload (may be empty).
    During: resolves ``session_start_hook.py`` via the SAME two-step cascade as every other hook
    (repo-own copy first, then ``motor_root`` from ``motor_destination_link.json``). If found, runs
    it and forwards its returncode (session_start_hook.py itself is ALSO fail-open internally and
    always exits 0 -- this cascade only matters when the FILE itself cannot be located at all).
    After: if the target is NOT found, instead of writing to stderr and exiting 2, prints a single
    schema-compliant JSON payload (``hookSpecificOutput.additionalContext`` + root-level
    ``systemMessage``, same shape ``session_start_hook.py`` itself emits) to stdout and exits 0 --
    the session opens with a visible warning instead of refusing to start.
    """
    boot = (
        "import sys,json,subprocess; from pathlib import Path; "
        "r=next((p for p in [Path('.').resolve()]+list(Path('.').resolve().parents) "
        "if (p/'.claude').exists()),Path('.').resolve()); "
        "e=r/'.agent'/'hooks'/'session_start_hook.py'; "
        "l=r/'.agent'/'config'/'motor_destination_link.json'; "
        "e=e if e.exists() else ((Path(json.loads(l.read_text(encoding='utf-8-sig'))['motor_root'])"
        "/'.agent'/'hooks'/'session_start_hook.py') if l.exists() else e); "
        "m=Path(json.loads(l.read_text(encoding='utf-8-sig'))['motor_root']).resolve()"
        " if (not e.exists() and l.exists()) else None; "
        "b=(m/'scripts'/'memory_context.py') if m is not None and "
        "(m/'scripts'/'memory_context.py').exists() else None; "
        "c=('Carga manual: python '+str(b)+' --bootstrap si el script existe.' if b "
        "else 'Consulta el protocolo manual del AGENTS.md del destino.'); "
        "sys.exit(subprocess.run([sys.executable,str(e)],input=sys.stdin.buffer.read(),"
        "cwd=str(r)).returncode) if e.exists() else "
        "print(json.dumps({'hookSpecificOutput':{'hookEventName':'SessionStart',"
        "'additionalContext':'Memoria del proyecto NO disponible en este arranque: "
        "session_start_hook.py no encontrado en este destino (ni via motor_destination_link.json). "
        "Sesion continua sin contexto automatico (fail-open deliberado, WOT-2026-058a). "
        "'+c},"
        "'systemMessage':'SessionStart degradado: hook de memoria ausente en este destino; "
        "la sesion continua sin memoria automatica (fail-open deliberado, WOT-2026-058a).'}))"
    )
    return 'python -c "' + boot + '"'


def _emit_memory_notice(data: bytes, root: Path) -> None:
    """Aviso de memoria, sin bloquear (WOT-2026-216e).

    Before: ``guard_paths`` esta resuelto y todavia no ha corrido.
    During: pide el texto a ``pretooluse_memory_admit_notice`` y lo escribe con
        ``os.write``; todo fallo se ignora. No se usa ``print``: con la salida
        cerrada, Python acabaria con rc 120 y un bloqueo (rc 2) dejaria de serlo.
    After: como mucho una linea JSON en stdout; nunca cambia el rc.
    """
    if _memory_notice is None:
        return
    try:
        notice = _memory_notice.notice_for_payload(data, root)
        if not notice:
            return
        body = {"hookEventName": "PreToolUse", "additionalContext": notice}
        line = json.dumps({"hookSpecificOutput": body}, separators=(",", ":"))
        os.write(1, (line + "\n").encode("utf-8"))
    except Exception:
        return


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    repo_root = resolve_repo_root(argv[0] if argv else None)
    data = sys.stdin.buffer.read()

    # WOT-2026-038c: the settings.json boot invokes this with cwd=<cwd-root>
    # and NO argv, so repo_root above reflects only the caller's cwd. When
    # the payload's file_path(s) live in a DIFFERENT but AUTHORIZED root
    # (motor<->destino link), re-target the guard invocation's cwd to that
    # root instead of blocking as "fuera del repo". Fail-closed: if any
    # payload path falls outside every authorized root, keep the original
    # repo_root (guard_paths will correctly reject it).
    payload_paths = _payload_paths(data)
    effective_root = repo_root
    if payload_paths:
        roots = _authorized_roots(repo_root, payload_paths)
        selected = _select_root_for_paths(roots, payload_paths)
        if selected is not None:
            effective_root = selected

    guard = resolve_guard_paths(effective_root)
    if guard is None:
        sys.stderr.write(_FAIL_CLOSED_MSG)
        return 2
    _emit_memory_notice(data, effective_root)
    # Trusted: guard is the canonical guard_paths.py resolved above; no shell.
    guard_paths_rc = subprocess.run(  # noqa: S603
        [sys.executable, str(guard)], input=data, cwd=str(effective_root)
    ).returncode
    if guard_paths_rc != 0:
        return guard_paths_rc

    # WOT-2026-089x: a SECOND, independent-domain guard chained after
    # guard_paths.py's security check passes. Additive by design -- its
    # absence never blocks a write that guard_paths already authorized (see
    # resolve_guard_channel_identity's docstring); its own exit code DOES
    # propagate when it IS present and blocks (deteccion de forma, not
    # security). Keeping this chain inside the fixed canonical bootstrap
    # (rather than a second settings.json entry) is what lets
    # check_claude_settings_portability.py keep its invariant: exactly one
    # literal command is ever accepted for the write-gating PreToolUse hook.
    channel_guard = resolve_guard_channel_identity(effective_root)
    if channel_guard is None:
        return 0
    return subprocess.run(  # noqa: S603
        [sys.executable, str(channel_guard)], input=data, cwd=str(effective_root)
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
