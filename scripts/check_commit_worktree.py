#!/usr/bin/env python3
"""Pre-commit guard: never commit from the motor's DETACHED consumption checkout.

Why this exists (WOT-2026-024s, incident 2026-07-14)
----------------------------------------------------
The motor is consumed through TWO worktrees of the SAME git repo:

    <motor>_dev   -> branch `main`. Development happens HERE.
    <motor>       -> DETACHED. Consumption only. Never commit.

A session was launched with the primary checkout declared as "the motor" (a
natural reading: it is the directory that carries the repo's name). It worked
there, committed there, and its two commits ended up on a detached HEAD --
reachable from NO branch. They were one `sync_principal.py` away from being
garbage-collected. The work was only recovered because someone noticed.

`check_worktree_topology.py` already detects this and is fail-closed (exit 1),
with the right message. It was never RUN: it requires `--ticket` (it routes by
ticket prefix) and lives in the code-only pipeline's preflight, which that
session skipped. And it is wired into ZERO of the pre-commit hooks -- so the
commits sailed through all of them.

This guard closes the last gap: it needs no ticket, and it runs at the moment
of the commit, which is the last point where the mistake is still cheap.

The invariant is simpler and stronger than the ticket-routing one: a detached
consumption checkout is never a place to commit, whatever the ticket is.

Two ways this guard could have lied (both found by an adversarial audit, both closed)
------------------------------------------------------------------------------------
FAIL-OPEN. `_git_current_branch()` returns None when HEAD is detached *and* when
git is missing or the path is not a repo. `_find_dev_worktree()` returns None
when no `_dev` exists *and* when `git worktree list` fails. Those two "I don't
know"s used to cancel out into "go ahead": with git broken, the guard waved
through the exact commit it exists to stop. A guard that turns ignorance into
permission is not fail-closed, whatever its docstring says.

The discriminant is the EMPTY SET: a `git worktree list` that works always names
at least the current worktree. So an empty list can only mean the query failed
-> exit 2, refuse to judge. "No _dev worktree exists" is a real, legitimate shape
(a single-checkout motor); "I could not enumerate the worktrees" is not.

FALSE RED. `_dev` itself can be detached -- a conflicted rebase, a bisect, a
checkout of an old SHA. The guard used to see "motor + detached + a _dev exists"
and block, even when the checkout it was blocking WAS `_dev`, with a message that
told the user to go commit in the very directory they were standing in.

The guard also checks the motor's local Git identity and the recent commit history:
the local `user.name`/`user.email` must match the most frequent author pair in the
last 200 commits, and a local config change cannot alter that history. This catches
identity drift before a commit or integration, even when the detached override is set.

Before: run from a git worktree (pre-commit sets cwd to the repo root).
During: (1) the detached-checkout check no-ops unless ALL of these hold -- this is
        the motor (MANIFEST.distribute), HEAD is detached, the worktree list is
        READABLE, a sibling `*_dev` worktree exists, and this checkout is NOT that
        `_dev`. Any other shape (a destination repo, a branch checkout, a
        single-worktree motor, `_dev` mid-rebase) passes. (2) The identity check,
        on any motor branch, compares `--local` with the most frequent author pair
        in the last 200 commits; absent local identity or no commits passes, and
        ALLOW_DETACHED_MOTOR_COMMIT does not skip it.
After:  exit 0 = safe to commit. exit 1 = the detached HEAD check OR a foreign
        local identity failed (the message gives the command to restore it).
        exit 2 = the topology, identity or history could not be determined; refusing
        to judge.

Escape hatch: set ALLOW_DETACHED_MOTOR_COMMIT=1 for a deliberate, declared
exception (e.g. a rescue operation on a temporary worktree). It is loud on
purpose: an override that is silent is an override that becomes a habit.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.check_worktree_topology import (
    _find_dev_worktree,
    _git_current_branch,
    _git_worktree_list,
)
from scripts.prefix_resolver import _git_env_without_repo_identity


ESCAPE_ENV = "ALLOW_DETACHED_MOTOR_COMMIT"
IDENTITY_SAMPLE = 200


def is_motor(root: Path) -> bool:
    """The motor is the repo carrying MANIFEST.distribute (same marker the
    installer and the health collector use to identify it)."""
    return (root / "MANIFEST.distribute").exists()


def check(root: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
    """Return (exit_code, message). See module docstring for the invariant."""
    env = os.environ if env is None else env

    if not is_motor(root):
        return 0, ""

    if _git_current_branch(root) is not None:
        # On a branch: commits land somewhere reachable. Fine.
        return 0, ""

    escaped = env.get(ESCAPE_ENV, "").strip() == "1"

    if not _git_worktree_list(root) and not escaped:
        # A working `git worktree list` always names at least the current worktree.
        # Empty means the query FAILED (git missing, not a repo, non-zero exit). We
        # cannot tell a safe checkout from the dangerous one -- so we do not pretend.
        return 2, (
            f"[commit-worktree] ERROR: cannot enumerate this repo's worktrees ({root}).\n"
            "  Without them I cannot tell the motor's DETACHED consumption checkout\n"
            "  from a legitimate one -- and guessing 'safe' is exactly how the incident\n"
            "  this guard exists to stop happened. Refusing to judge.\n"
            "\n"
            f"  Deliberate exception: {ESCAPE_ENV}=1 git commit ..."
        )

    dev = _find_dev_worktree(root)
    if dev is None:
        # No _dev worktree: this checkout is all there is, so a detached commit
        # here is the user's own business (single-checkout setups are valid).
        return 0, ""

    if dev == root:
        # This IS `_dev`, just detached -- a conflicted rebase, a bisect, an old SHA.
        # Not the consumption checkout, so not this guard's business. Blocking here
        # would print "go commit in _dev" to someone already standing in _dev.
        return 0, ""

    if escaped:
        return 0, (
            f"[commit-worktree] WARNING: committing from the DETACHED motor checkout "
            f"({root}) because {ESCAPE_ENV}=1 was set. The commit will NOT be reachable "
            f"from any branch until you point one at it."
        )

    return 1, (
        "[commit-worktree] ERROR: this is the motor's DETACHED consumption checkout.\n"
        f"  here : {root}  (detached HEAD -- commits land on NO branch)\n"
        f"  _dev : {dev}  (branch main -- development belongs HERE)\n"
        "\n"
        "  A commit made here is reachable from no branch and a sync_principal.py\n"
        "  away from being lost. Move your work to the _dev worktree and commit there.\n"
        "\n"
        f"  Deliberate exception (rescue, etc.): {ESCAPE_ENV}=1 git commit ..."
    )


def _git(root: Path, *args: str) -> tuple[int, str]:
    """Run one read-only git query with inherited repository identity removed.

    Before: ``root`` identifies the repository and ``args`` is a git query.
    During: runs git without repository identity environment overrides.
    After: returns git's rc and stdout without only its final newline.
    """
    try:
        done = subprocess.run(  # noqa: S603
            ["git", "-C", str(root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_git_env_without_repo_identity(),
        )
    except OSError:
        return 127, ""
    output = done.stdout
    if output.endswith("\n"):
        output = output[:-1]
    return done.returncode, output


def reference_identity(root: Path, rev: str = "HEAD") -> tuple[str, str] | None:
    """Return the most frequent author pair in the recent history.

    Before: ``rev`` resolves to a commit in ``root``.
    During: reads at most ``IDENTITY_SAMPLE`` commits from history.
    After: returns ``(name, email)`` or ``None`` when history is unreadable.
    """
    rc, output = _git(
        root, "log", f"-{IDENTITY_SAMPLE}", "--format=%an%x09%ae", rev, "--"
    )
    if rc != 0 or not output:
        return None
    records = output.split("\n")
    name, _, email = Counter(records).most_common(1)[0][0].partition("\t")
    return name, email


def check_local_identity(root: Path) -> tuple[int, str]:
    """Reject a motor-local identity that differs from its history.

    Before: ``root`` is a checkout whose local Git config may be shared.
    During: compares local ``user.name`` and ``user.email`` with the reference.
    After: returns 0 for a match or absent values, 1 for a foreign value, or 2
        when Git, the identity, or the history cannot be read.
    """
    if not is_motor(root):
        return 0, ""
    if _git(root, "rev-parse", "--git-dir")[0] != 0:
        return 2, f"[commit-identity] ERROR: git no responde en {root}."
    if _git(root, "rev-parse", "--verify", "-q", "HEAD")[0] != 0:
        return 0, ""
    expected = reference_identity(root)
    if expected is None:
        return 2, f"[commit-identity] ERROR: no se puede leer el historial de {root}."
    lines: list[str] = []
    for key, good in zip(("user.name", "user.email"), expected, strict=True):
        rc, value = _git(root, "config", "--local", "--get", key)
        if rc not in (0, 1):
            return 2, f"[commit-identity] ERROR: no se puede leer {key} en {root}."
        if rc == 0 and value != good:
            lines.append(f"  {key} = {value!r}; en el historial, {good!r}")
            lines.append(f'  arreglo: git -C "{root}" config --local {key} "{good}"')
    if not lines:
        return 0, ""
    return 1, "\n".join(
        [
            "[commit-identity] ERROR: la identidad del .git/config comun no es la del repositorio.",
            *lines,
            "  La comparten todos los worktrees: algun proceso hizo `git config` sin -C.",
            "  Si es la tuya, ponla con `git config --global` y quita la local.",
        ]
    )


def foreign_identities(root: Path, base: str, tip: str) -> list[str] | None:
    """List commits whose author or committer differs from the base reference.

    Before: ``base`` and ``tip`` resolve in ``root``.
    During: derives the expected identity from ``base``, never from the window.
    After: returns one diagnostic per foreign commit, or ``None`` if unreadable.
    """
    expected = reference_identity(root, base)
    rc, output = _git(
        root, "log", "--format=%h%x09%an%x09%ae%x09%cn%x09%ce", f"{base}..{tip}", "--"
    )
    if rc != 0 or expected is None:
        return None
    wrong: list[str] = []
    for line in output.split("\n") if output else []:
        fields = line.split("\t")
        if len(fields) != 5:
            return None
        sha, author_name, author_email, committer_name, committer_email = fields
        if (author_name, author_email) != expected or (
            committer_name,
            committer_email,
        ) != expected:
            wrong.append(
                f"{sha}: autor {author_name} <{author_email}>, confirmado por "
                f"{committer_name} <{committer_email}>; se espera "
                f"{expected[0]} <{expected[1]}>"
            )
    return wrong


def main(argv: list[str] | None = None) -> int:
    root = Path.cwd().resolve()
    code, message = check(root)
    if code == 0:
        if message:
            print(message)
        code, message = check_local_identity(root)
    if message:
        print(message, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
