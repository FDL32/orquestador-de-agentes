#!/usr/bin/env python3
"""
Worktree topology guard (WOT-2026-021g).

Blocks working a WOT ticket from the primary detached checkout of the motor
(the exact topology that caused the WOT-2026-019f work-loss incident on
2026-07-09: the Builder's mutation-verify collided with a concurrent commit
from CTL-2026-012j in the same shared checkout). This is the ONLY place
where the write discipline "WOT tickets are worked in the _dev worktree,
branch main; the primary checkout is detached/consume-only" lives.

scripts/prefix_resolver.py::guard() answers a DIFFERENT question ("is cwd
the same repo as motor_root") and, for WOT, deliberately does NOT enforce
which worktree/branch to use -- that discipline belongs here, exclusively.

For WOT there are TWO independent verifications, BOTH mandatory:
  Verification A (worktree of the motor): cwd must be a linked worktree of
    the same repo as motor_root, on branch 'main', and that worktree's
    toplevel must match an entry of `git worktree list` whose directory
    name ends in "_dev". Since WOT-2026-040q a per-flight worktree on branch
    'flight/<suffix>' whose suffix matches the ticket is ALSO valid; since
    WOT-2026-040p, that flight path additionally requires a CLEAN INDEX (no
    staged residue -- absorbs WOT-2026-040m).
  Verification B (active workspace), evaluated ONLY if A passed: the active
    workspace (--project-root) must be the destination that the WOT prefix
    resolves to, via prefix_resolver.resolve_prefix -- the same mechanism
    every other prefix uses. (Until WOT-2026-023i this was derived by
    destination_id instead, because the workspace link carried
    ticket_prefix: null; the link now declares "WOT" and the bespoke lookup
    is gone.)

For any other prefix (destinations, e.g. CTL/EXF): the motor being detached
is expected (no _dev requirement); only the active workspace must match the
destination resolved by prefix_resolver.resolve_prefix(). Since
WOT-2026-104h the DESTINATION workspace must ALSO be a linked worktree of
its repo, never the primary checkout: two sessions sharing one destination
checkout collide on work_plan.md/execution_log.md/backlog. The same
requirement applies to the WOT destination in Verification B. That check
(`_check_destination_is_linked_worktree`) reuses the `git worktree list`
primitives of Verification A, and requires `project_root` to be the ROOT of
the worktree it reports: a workspace nested inside some repo is NOT
verifiable and fails closed (exit 2), never exit 0 by git's walk-up.

CLI:
    python scripts/check_worktree_topology.py --ticket <TICKET_OR_PROJECT>
        [--motor-root <PATH>] [--project-root <PATH>] [--allow-diagnostic]

Env:
    WORKTREE_GUARD_BYPASS=1  same effect as --allow-diagnostic.

Exit codes:
    0 = topology correct for the resolved prefix.
    1 = topology incorrect (WOT in the primary detached checkout, _dev
        missing, the active workspace does not match what is expected
        for the resolved prefix, or the destination workspace is its
        repo's primary checkout instead of a linked worktree).
    2 = contract incoherence (delivery_authority in the active work_plan.md
        does not match the prefix), the prefix/project could not be
        resolved at all, the destination topology could not be determined,
        or work_plan.md is present but UnicodeDecodeError
        makes it unreadable ("ilegible", fail-closed).
    With --allow-diagnostic / WORKTREE_GUARD_BYPASS=1: ALWAYS exits 0,
    prints the real verdict (including what would have blocked) prefixed
    with "[DIAGNOSTIC MODE]". This does NOT skip the topology rule, it only
    lets the guard be inspected without blocking.

NOTE: this script never CREATES the _dev worktree. It only warns and points
to scripts/setup_dev_worktree.ps1 as a reference for the user to run.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent))
import prefix_resolver


DEV_SUFFIX = "_dev"


def _git_common_dir(path: Path) -> Path | None:
    """Resolve the absolute git-common-dir for path, or None on failure.

    Before: path is a directory that may or may not be a git worktree.
    During: invokes `git -C <path> rev-parse --path-format=absolute
            --git-common-dir` with check=False. The --path-format=absolute
            flag is mandatory (see scripts/prefix_resolver.py::_git_common_dir
            for the full rationale: without it, a relative raw output
            resolves against the calling process's cwd, not against <path>,
            and the match is never True for the real use case).
    After: returns the resolved absolute Path, or None if path is not a git
          repo or git is not on PATH. Callers must fail closed on None.
    """
    git = prefix_resolver._git_executable()
    if git is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            [
                git,
                "-C",
                str(path),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    if not raw:
        return None
    return Path(raw).resolve()


def _git_current_branch(path: Path) -> str | None:
    """Return the short branch name checked out at path, or None if detached
    or path is not a git repo / git missing from PATH."""
    git = prefix_resolver._git_executable()
    if git is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            [git, "-C", str(path), "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    branch = result.stdout.strip()
    return branch or None


def _git_worktree_list(motor_root: Path) -> list[Path]:
    """Return the list of worktree toplevel paths for the repo at motor_root.

    Before: motor_root is a directory that may or may not be a git repo.
    During: runs `git -C <motor_root> worktree list --porcelain` and parses
            lines starting with "worktree ".
    After: returns a list of absolute Paths (one per worktree entry), or an
          empty list if motor_root is not a git repo / git is unavailable.
    """
    git = prefix_resolver._git_executable()
    if git is None:
        return []
    try:
        result = subprocess.run(  # noqa: S603
            [git, "-C", str(motor_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return []
    if result.returncode != 0:
        return []
    return [
        Path(line[len("worktree ") :].strip()).resolve()
        for line in result.stdout.splitlines()
        if line.startswith("worktree ")
    ]


def _find_dev_worktree(motor_root: Path) -> Path | None:
    """Find the worktree entry whose directory basename ends in '_dev'.

    Before: motor_root is a git repo (or a worktree of one).
    During: scans `git worktree list --porcelain` (run with -C motor_root)
            for an entry whose basename ends in DEV_SUFFIX. The suffix is
            compared against the real basename of the worktree entry, never
            a hardcoded repo name.
    After: returns the matching worktree Path, or None if no such entry
          exists (the _dev worktree has not been created yet).
    """
    for wt_path in _git_worktree_list(motor_root):
        if wt_path.name.endswith(DEV_SUFFIX):
            return wt_path
    return None


def _flight_suffix_of(ticket: str) -> str | None:
    """The NNNx suffix of a canonical WOT ticket, for matching flight/<suffix>.

    WOT-2026-027h -> '027h'. Returns None for a project name / malformed id
    (a flight worktree only exists for a real ticket)."""
    if not prefix_resolver.TICKET_ID_RE.match(ticket):
        return None
    return ticket.rsplit("-", 1)[-1]


def _index_has_staged_changes(path: Path) -> bool | None:
    """True if the INDEX differs from HEAD (staged residue); False if clean.

    Before: path is a git worktree.
    During: runs `git -C <path> diff-index --cached --quiet HEAD --`, which
            compares the INDEX against HEAD and prints nothing. Exit 0 = no
            staged differences; exit 1 = there ARE staged differences; any
            other code (or git missing / not a repo / unborn HEAD) = cannot
            determine.
    After: returns True/False, or None when the index could not be read.
          This is the WOT-2026-040m surface: after a `git checkout`, the
          WORKING TREE can look clean while the INDEX still carries a staged
          change (a reverted guard re-introduced via the index). `git status
          --porcelain` of the working tree alone would not have caught it.
    """
    git = prefix_resolver._git_executable()
    if git is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            [
                git,
                "-C",
                str(path),
                "diff-index",
                "--cached",
                "--quiet",
                "HEAD",
                "--",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    return None


def _check_index_clean(cwd: Path, ticket: str) -> tuple[int, str] | None:
    """Fail closed when the worktree's INDEX carries staged residue.

    WOT-2026-040p (absorbs WOT-2026-040m). Enforced for the per-flight
    topology: a flight worktree that re-introduces a change through the INDEX
    (working tree clean, staged not) is not a valid place to start a ticket.

    Before: cwd is the worktree already accepted by Verification A.
    During: reads the index via _index_has_staged_changes. None (unreadable)
        -> exit 2 (cannot determine); True (staged residue) -> exit 1.
    After: returns None when the index is clean, or (code, message).
    """
    staged = _index_has_staged_changes(cwd)
    if staged is None:
        return (
            2,
            f"no se pudo verificar el INDICE del worktree {cwd}: git no pudo "
            "comparar el indice contra HEAD (git ausente, no es repo, o HEAD "
            "sin commit). No se puede confirmar el estado del ticket "
            f"{ticket}.",
        )
    if staged:
        return (
            1,
            f"Ticket {ticket}: el INDICE del worktree {cwd} tiene cambios "
            "STAGED que difieren de HEAD (WOT-2026-040m). El working tree "
            "puede verse limpio, pero el indice no lo esta: un checkout/"
            "restore dejo residuo staged. Limpia el indice "
            "(`git restore --staged .`) antes de arrancar el ticket.",
        )
    return None


def _check_wot_topology(
    cwd: Path, motor_root: Path, project_root: Path, ticket: str
) -> tuple[int, str]:
    """Verification A (motor worktree) + Verification B (active workspace).

    Before: cwd is where the agent is running from; motor_root is the
            motor repo root; project_root is the active session workspace.
    During: Verification A -- cwd and motor_root must share the same
            git-common-dir (same repo). If either side cannot be resolved
            (not a git repo, git missing), fails closed: "cannot determine
            topology" (exit 2, distinguishable from a confirmed mismatch).
            If they ARE the same repo: cwd's branch must be 'main' AND
            cwd's toplevel must match a `git worktree list` entry whose
            basename ends in "_dev". If the branch isn't main or the
            toplevel doesn't match that _dev entry -> exit 1 with the exact
            instruction to use _dev. If no _dev entry exists at all -> exit
            1 with the "create _dev" message (never auto-created here).
            Verification B runs ONLY if A returned exit 0 (via
            _verify_wot_workspace): reads the ticket_prefix of the KNOWN
            project_root with prefix_resolver.resolve_prefix_for_destination
            (WOT-2026-097; it does not scan or guess among candidates). If
            project_root's link is missing/unreadable/without prefix -> exit
            2, "cannot determine" (NOT exit 1, which means "the workspace is
            the wrong one"); if it declares a prefix other than WOT -> exit 1.
    After: returns (exit_code, message).
    """
    cwd_common = _git_common_dir(cwd)
    motor_common = _git_common_dir(motor_root)
    if cwd_common is None or motor_common is None:
        return (
            2,
            f"no se puede determinar topologia: cwd ({cwd}) no es worktree "
            f"del mismo repo que motor_root ({motor_root}) -- git-common-dir "
            "no resoluble para uno de los dos (no es repo git, o git no "
            "esta en PATH)",
        )
    if cwd_common != motor_common:
        return (
            2,
            f"no se puede determinar topologia: cwd ({cwd}) no es worktree "
            f"del mismo repo que motor_root ({motor_root})",
        )

    branch = _git_current_branch(cwd)
    cwd_toplevel = _git_common_dir_toplevel(cwd)

    # WOT-2026-040q: worktree-por-vuelo es topologia valida ademas del canonico
    # _dev/main. Un vuelo paralelo corre en su propia worktree en rama
    # flight/<suffix> (git rechaza 'main' en varias worktrees a la vez, asi que
    # cada vuelo NECESITA su rama). El ticket WOT-2026-027h solo es valido desde
    # una worktree cuya rama sea flight/027h -- un vuelo/ticket CRUZADO
    # (WOT-2026-025i desde flight/027h) FALLA fail-closed.
    flight_suffix = _flight_suffix_of(ticket)
    if flight_suffix is not None and branch == f"flight/{flight_suffix}":
        # WOT-2026-040p: ademas de la rama correcta, el INDICE debe estar
        # limpio (absorbe 040m: un checkout que dejo un fichero STAGED).
        index_issue = _check_index_clean(cwd, ticket)
        if index_issue is not None:
            return index_issue
        return _verify_wot_workspace(motor_root, project_root)

    # Camino canonico: la worktree _dev en rama main.
    dev_entry = _find_dev_worktree(motor_root)
    if dev_entry is None:
        return (
            1,
            "Crea la worktree _dev: .\\scripts\\setup_dev_worktree.ps1",
        )
    if branch != "main" or cwd_toplevel != dev_entry.resolve():
        # Mensaje discriminante: si la rama es un flight/* que NO casa el
        # ticket, es un cruce vuelo/ticket, no el caso 'checkout principal'.
        if branch and branch.startswith("flight/"):
            return (
                1,
                f"Ticket {ticket} no puede trabajarse desde la rama {branch}: "
                f"el vuelo esperaria la rama flight/{flight_suffix}. Vuelo/ticket "
                "CRUZADO (WOT-2026-040q).",
            )
        # WOT-2026-126c: una rama de sesion T3 (ni main, ni flight/<suffix>)
        # NO es topologia WOT valida; el rechazo nombra AMBAS alternativas
        # canonicas, no solo _dev, para orientar tambien a quien trabaja
        # dentro de un vuelo con worktree flight/<suffix>.
        mensaje = (
            "Ticket WOT escribe en el MOTOR: usa la worktree _dev (rama "
            "main, scripts/setup_dev_worktree.ps1)"
        )
        if flight_suffix is not None:
            mensaje += f" o, en tu vuelo, la rama flight/{flight_suffix}"
        return (1, mensaje + ".")

    return _verify_wot_workspace(motor_root, project_root)


def _verify_wot_workspace(motor_root: Path, project_root: Path) -> tuple[int, str]:
    """Verification B: the active workspace must be the WOT destination.

    Shared by BOTH valid motor topologies (canonical _dev/main and the
    per-flight worktree, WOT-2026-040q): once Verification A accepts the
    motor worktree, the workspace check is identical.

    WOT-2026-097 (fix de causa raiz): esta verificacion recibe `project_root`
    -- el workspace YA CONOCIDO que quiere comprobar -- pero hasta esta
    revision lo ignoraba al resolver: llamaba a `resolve_prefix(WOT_PREFIX,
    motor_root)`, que ADIVINA "el" unico destino WOT entre N candidatos y
    devuelve None en cuanto hay mas de uno, y solo DESPUES comparaba ese
    resultado adivinado contra `project_root`. Eso hacia FALLAR (exit 2,
    "ambiguo") un workspace perfectamente valido con N worktrees paralelos
    del mismo destino -- el patron que esta misma linea de tickets viene
    validando en vivo (WOT-2026-039c) -- aunque el `project_root` recibido
    declarase WOT sin ninguna ambiguedad en SU PROPIO link.

    El fix resuelve por el PATH YA CONOCIDO (`resolve_prefix_for_destination`,
    lectura directa de `project_root/.agent/config/motor_destination_link.
    json`, sin escanear ni desambiguar entre candidatos) y compara ESE
    resultado contra el prefijo esperado. No hace falta que exista un UNICO
    destino WOT en el sistema entero; solo hace falta que ESE path concreto
    declare WOT. `resolve_prefix` (la funcion que adivina) no se toca: otros
    consumidores pueden depender de su semantica actual.

    WOT-2026-104h: superada la comprobacion de prefijo, el workspace WOT debe
    ser ademas una worktree ENLAZADA de su repo (nunca el checkout principal),
    con la misma exigencia que el camino de destinos no-WOT."""
    actual_prefix = prefix_resolver.resolve_prefix_for_destination(project_root)
    if actual_prefix is None:
        return (
            2,
            f"no se pudo derivar el ticket_prefix del workspace {project_root}: "
            "su motor_destination_link.json no existe, no es JSON valido, o no "
            "declara ticket_prefix. Diagnostico: "
            "python scripts/prefix_resolver.py --verify",
        )
    if actual_prefix != prefix_resolver.WOT_PREFIX:
        return (
            1,
            f"Ticket WOT necesita un workspace con ticket_prefix == "
            f"{prefix_resolver.WOT_PREFIX}, pero {project_root} declara "
            f"ticket_prefix == {actual_prefix}.",
        )
    linked_issue = _check_destination_is_linked_worktree(project_root)
    if linked_issue[0] != 0:
        return linked_issue
    return (
        0,
        "topologia correcta: worktree del motor (_dev/main) y workspace "
        "correctos (worktree enlazada del destino)",
    )


def _git_common_dir_toplevel(path: Path) -> Path | None:
    """Return the toplevel (worktree root) for path, or None on failure."""
    git = prefix_resolver._git_executable()
    if git is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            [git, "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    if not raw:
        return None
    return Path(raw).resolve()


def _check_destination_is_linked_worktree(project_root: Path) -> tuple[int, str]:
    """The destination workspace must be a LINKED worktree, not its primary.

    WOT-2026-104h. Verification A already forbids working the MOTOR from its
    primary checkout; until this check the repo_destino side had no
    equivalent, so two parallel sessions could share the same project_root
    and collide on work_plan.md/execution_log.md/backlog.

    Before: project_root is the active destination workspace.
    During: resolves its toplevel and the repo's full worktree list with the
            SAME primitives Verification A uses (rev-parse --show-toplevel
            plus `git worktree list --porcelain`). Both of those ASCEND the
            directory tree, so any path nested inside a repo would resolve
            to an ancestor: project_root must therefore BE the toplevel it
            reports (WOT-2026-104h r2, H1). That listing always prints the
            primary working tree FIRST, followed by every linked worktree,
            so worktrees[0] is the primary checkout.
    After: returns (1, msg) when project_root IS the primary checkout;
          (0, msg) when it is a linked worktree; (2, msg) when the topology
          cannot be determined (not a git repo, a nested directory whose
          toplevel is an ancestor, git unavailable, empty list) -- same
          fail-closed semantics as Verification A, so an unverifiable
          workspace is never waved through.
    """
    toplevel = _git_common_dir_toplevel(project_root)
    worktrees = _git_worktree_list(project_root)
    if toplevel is None or not worktrees:
        return (
            2,
            f"no se puede determinar topologia del destino: {project_root} no "
            "es un repo git legible (o git no esta en PATH). No se puede "
            "confirmar que el workspace sea una worktree enlazada.",
        )
    expected_root = project_root.resolve()
    if toplevel != expected_root:
        # git rev-parse / worktree list ASCEND, so a directory nested inside
        # any repo reports an ANCESTOR as its toplevel. Accepting that would
        # be a false green for a workspace that is not a checkout at all
        # (the real failure WOT-2026-104f documents: the launcher left an
        # empty directory instead of running `git worktree add`).
        return (
            2,
            f"no se puede determinar topologia del destino: {project_root} no "
            f"es la raiz de una worktree propia -- git resuelve {toplevel} "
            "ascendiendo por el arbol, asi que este path NO es un checkout "
            "aislado. No se puede confirmar que el workspace sea una worktree "
            "enlazada.",
        )
    primary = worktrees[0]
    if toplevel == primary:
        return (
            1,
            f"el workspace del destino {project_root} es el checkout PRINCIPAL "
            f"de su repo ({primary}), no una worktree ENLAZADA (WOT-2026-104h). "
            "Dos sesiones sobre el mismo checkout comparten work_plan.md, "
            "execution_log.md y backlog: trabaja desde una worktree enlazada "
            "(`git worktree add`) cuyo sufijo coincida con la sesion.",
        )
    return (0, f"worktree enlazada del destino correcta: {toplevel}")


def _check_destination_topology(
    prefix: str, cwd: Path, motor_root: Path
) -> tuple[int, str]:
    """Verification for non-WOT prefixes: cwd must equal the resolved
    destination_root for that prefix, AND be a linked worktree of it. The
    motor being detached is expected and NOT checked here (no _dev
    requirement for destinations).

    Before: prefix is a resolved ticket prefix (e.g. "CTL", "EXF").
    During: resolves prefix via prefix_resolver.resolve_prefix_known with the
            known destination (cwd, which callers pass as project_root)
            (WOT-2026-126b). If it cannot be resolved -> exit 2 naming the
            reason. If cwd != resolved -> exit 1.
            Once cwd matches the resolved destination, it must also pass
            _check_destination_is_linked_worktree (WOT-2026-104h): the
            destination's primary checkout -> exit 1; undeterminable -> 2.
    After: returns (exit_code, message).
    """
    resolution = prefix_resolver.resolve_prefix_known(prefix, motor_root, cwd)
    resolved = resolution.path
    if resolved is None:
        reason = prefix_resolver.describe_reason(resolution, prefix)
        return (2, f"prefijo desconocido: {prefix} (razon: {reason})")
    if cwd.resolve() != resolved.resolve():
        return (1, f"Ticket {prefix} necesita el workspace {resolved}, no {cwd}.")
    linked_issue = _check_destination_is_linked_worktree(cwd)
    if linked_issue[0] != 0:
        return linked_issue
    return (
        0,
        f"topologia correcta: workspace {resolved} coincide con {prefix} "
        "(worktree enlazada)",
    )


def _check_contract_coherence(
    motor_root: Path, prefix: str | None
) -> tuple[int, str] | None:
    """Cross delivery_authority (from the ACTIVE work_plan.md, if any)
    against the resolved prefix. WOT must carry repo_motor; any other
    prefix must carry repo_destino. Returns None if there's no work_plan.md
    to check (not blocking: this guard runs in preflight, possibly before a
    plan exists), if work_plan.md is present but OSError makes it unreadable
    (semántica BASE: no hay veredicto, no bloqueo), if the motor's
    collaboration is in its NEUTRAL SEED state (no active ticket;
    WOT-2026-092m), or if the work_plan is in a TERMINAL state (a closed
    ticket's contract must not block the launch of a new ticket of another
    prefix -- WOT-2026-021s; the residual COMPLETED work_plan of a prior WOT
    would otherwise false-block any CTL start with "incoherencia de contrato").
    Returns (2, msg) if work_plan.md is present but UnicodeDecodeError makes
    it unreadable (fail-closed: "ilegible").
    Returns (exit_code, message) on a genuine live mismatch.
    """
    work_plan_path = motor_root / ".agent" / "collaboration" / "work_plan.md"
    if not work_plan_path.exists():
        return None
    try:
        content = work_plan_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return (
            2,
            "contrato ilegible: work_plan.md no es UTF-8 válido (fail-closed)",
        )
    except OSError:
        return None

    agent_dir = motor_root / ".agent"
    sys.path.insert(0, str(agent_dir))
    import scope_gate
    import state_validation

    # A work_plan in a terminal state is a CLOSED ticket's contract -> it must
    # not block a new ticket. The 3 irreversible terminals mirror the canonical
    # source bus/state_machine.py IRREVERSIBLE_TERMINAL_STATES; they are
    # replicated inline (not imported) because bus/ hangs off motor_root, NOT
    # off .agent/ (the only dir this guard adds to sys.path) -- importing bus
    # here would raise ImportError. get_status returns "UNKNOWN" when there's no
    # Estado marker, which is NOT terminal, so a plan-less/Estado-less work_plan
    # still gets its contract crossed (the genuine-incoherence path is intact).
    # Normalize the raw status: uppercase + first whitespace token, so a
    # decorated marker ("completed", "COMPLETED (archivado)", "COMPLETED ✅")
    # still matches the bare terminal literal.
    terminal_states = frozenset({"COMPLETED", "SUPERSEDED", "BLOCKED_FINAL"})
    raw_status = state_validation.get_status(content, "**Estado:**")
    normalized_status = (
        raw_status.strip().upper().split()[0] if raw_status.strip() else ""
    )
    if normalized_status in terminal_states:
        return None

    # WOT-2026-092m: the motor's most common resting state is its NEUTRAL SEED
    # (work_plan.md with `**ID:** none` + `**Estado:** READY_TO_START` and no
    # `delivery_authority` key). read_delivery_authority defaults a missing key
    # to "repo_motor", so ANY non-WOT ticket (CTL/EXF) launched against the
    # untouched seed used to false-block with "incoherencia de contrato". The
    # canonical discriminator already exists (state_validation.
    # is_seed_neutral_state) and requires BOTH work_plan.md AND execution_log.md
    # to carry the neutral projection -- the verdict is not derived from a new,
    # bespoke list of sentinels. Fail-closed on the log side: if
    # execution_log.md is absent or unreadable we do NOT open the exemption
    # (only the confirmed presence of both neutral files opens it), so an
    # orphan work_plan still gets its contract crossed.
    log_path = motor_root / ".agent" / "collaboration" / "execution_log.md"
    try:
        log_content = log_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        log_content = None
    if log_content is not None and state_validation.is_seed_neutral_state(
        content, log_content
    ):
        return None

    delivery_authority = scope_gate.read_delivery_authority(content)
    expected = "repo_motor" if prefix == prefix_resolver.WOT_PREFIX else "repo_destino"
    if delivery_authority != expected:
        return (
            2,
            f"incoherencia de contrato: prefijo {prefix} vs delivery_authority "
            f"{delivery_authority}",
        )
    return None


def check_topology(
    ticket_or_project: str,
    cwd: Path,
    motor_root: Path,
    project_root: Path,
) -> tuple[int, str]:
    """Dispatch to the WOT or destination verification, after checking
    contract coherence when a work_plan.md is present.

    Before: ticket_or_project is a ticket ID or project name.
    During: extracts the prefix (raises for malformed IDs -> exit 2),
            checks delivery_authority coherence first (if a work_plan.md
            exists) -- an incoherence short-circuits before any topology
            check. Then dispatches: WOT -> _check_wot_topology (with
            project_root); a ticket prefix -> _check_destination_topology
            (with project_root as the "cwd" being compared against the
            resolved destination); a bare project name -> the same
            destination comparison done inline, including the
            linked-worktree check (WOT-2026-104h).
    After: returns (exit_code, message).
    """
    try:
        prefix = prefix_resolver.extract_prefix(ticket_or_project)
    except ValueError as exc:
        return (2, str(exc))

    coherence_issue = _check_contract_coherence(motor_root, prefix)
    if coherence_issue is not None:
        return coherence_issue

    if prefix == prefix_resolver.WOT_PREFIX:
        return _check_wot_topology(cwd, motor_root, project_root, ticket_or_project)
    if prefix is not None:
        return _check_destination_topology(prefix, project_root, motor_root)
    # Project name (no ticket prefix): resolve like prefix_resolver.guard does.
    resolution = prefix_resolver.resolve_prefix_known(
        ticket_or_project, motor_root, project_root, by_name=True
    )
    resolved = resolution.path
    if resolved is None:
        return (
            2,
            f"prefijo desconocido: {ticket_or_project} (razon: {resolution.reason})",
        )
    if project_root.resolve() != resolved.resolve():
        return (
            1,
            f"Ticket {ticket_or_project} necesita el workspace {resolved}, "
            f"no {project_root}.",
        )
    linked_issue = _check_destination_is_linked_worktree(project_root)
    if linked_issue[0] != 0:
        return linked_issue
    return (
        0,
        f"topologia correcta: workspace {resolved} coincide con "
        f"{ticket_or_project} (worktree enlazada)",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Worktree topology guard: blocks WOT tickets worked from "
        "the primary detached checkout instead of the _dev worktree."
    )
    parser.add_argument("--ticket", required=True, help="Ticket ID or project name.")
    parser.add_argument(
        "--motor-root", help="Path to the motor repo (auto-discovered if omitted)."
    )
    parser.add_argument(
        "--project-root",
        help="Active session workspace (defaults to cwd if omitted).",
    )
    parser.add_argument(
        "--allow-diagnostic",
        action="store_true",
        help="Always exit 0; print the real verdict with [DIAGNOSTIC MODE]. "
        "Does not skip the rule, only unblocks debugging.",
    )
    args = parser.parse_args(argv)

    diagnostic = args.allow_diagnostic or os.environ.get("WORKTREE_GUARD_BYPASS") == "1"

    cwd = Path.cwd()
    # Normalize arguments during parsing (WOT-2026-043r).
    motor_root = (
        Path(args.motor_root).resolve()
        if args.motor_root
        else prefix_resolver.discover_motor_root(cwd)
    )
    if motor_root is None:
        print("[ERROR] Cannot discover motor_root (use --motor-root)", file=sys.stderr)
        return 0 if diagnostic else 2
    project_root = (
        Path(args.project_root).resolve() if args.project_root else Path.cwd()
    )

    exit_code, message = check_topology(args.ticket, cwd, motor_root, project_root)

    if diagnostic:
        print(
            f"[DIAGNOSTIC MODE] veredicto real: "
            f"{'bloqueado' if exit_code != 0 else 'OK'}, motivo: {message}",
            file=sys.stderr,
        )
        return 0

    stream = sys.stderr if exit_code != 0 else sys.stdout
    prefix_tag = "[ERROR]" if exit_code != 0 else "[OK]"
    print(f"{prefix_tag} {message}", file=stream)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
