#!/usr/bin/env python3
# ruff: noqa: S603, S607
"""Check git commit messages for closeout-unblock evidence.

Before: ``motor_root`` is a Git repository and the audited range is resolvable.
The verifier has no dependency on the ignored session ledger.
During: derive declarative and corrected non-declarative candidates from
``git log`` and compare their commit-message markers with the closed baseline.
After: print every finding and return 0 only when no required trace or
classification is missing.

LIMITE DECLARADO: this protects the session-close evidence path for commits
that touch the declared guard surfaces and gate machinery. It does not detect
an unblock that touches neither surface, and it does not prevent local commits.
The source of guard surfaces is the versioned ``GUARD_DIRS`` and
``GUARD_PREFIXES`` imported from ``scripts/check_guard_wiring.py``; the
gate-machinery list is ``GATE_SURFACES``.
"""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path


try:
    from scripts.check_guard_wiring import GUARD_DIRS, GUARD_PREFIXES
except ModuleNotFoundError:
    from check_guard_wiring import GUARD_DIRS, GUARD_PREFIXES


MOTOR_ROOT = Path(__file__).resolve().parent.parent
# Measured from the repo_destino, not from the motor. Keep this explicit so a
# future maintainer cannot silently replace it with motor HEAD^.
CUTOFF_SHA = "ac56dcc77d80dbe350a73b7deaf9286e7f74d5c1"
GATE_SURFACES = frozenset(
    {
        "scripts/prepush_check.py",
        "scripts/guard_denominator_policy.yaml",
        "scripts/check_guard_wiring.py",
        ".pre-commit-config.yaml",
    }
)
GRANDFATHERED_SHAS = (
    # Closed five-SHA baseline re-measured against origin/main.  The first
    # entry is the pre-existing L6 gate commit in this flight range; the next
    # three preserve the historical hotfix/unblock control set.  Those four
    # predate this verifier and cannot be retrofitted with a message marker.
    "8c939150fdfdb86917986281ff1bc64829d7a9bf",
    "5939847e999004805b19a371a534a6bcc9d3b46b",
    "dab5b66274bbd4ef76a9f7a49e4b240f48f71ad5",
    "c344854e975c5932d5c75813796ce96f4c359c4e",
    # Fifth entry, a different case: WOT-2026-251b (cherry-pick, 2026-12-01)
    # is LATER than this verifier and omitted its NOT_PREEXISTING_UNBLOCK
    # marker.  Re-measured on 2026-12-02 over origin/main..ffd4c459 (76
    # commits): it was the only finding.  Admitted by explicit user decision
    # instead of rewriting the flight history.  Not a precedent: a new commit
    # without marker must be fixed before it lands.
    "68bd78404a455e0834057df3697920e2cbdacd92",
    # Entries six to eight, WOT-2026-231s: WOT-2026-239d (two commits) and
    # WOT-2026-239f (one) are new barriers, not unblocks, and landed in the
    # flight branch without the NOT_PREEXISTING_UNBLOCK marker.  Measured on
    # 2026-12-03 over origin/main..0f508b62 (26 commits): the only findings.
    # Admission instead of rewriting the flight history requires an explicit
    # user decision, recorded in the WOT-2026-231s ticket.  Not a precedent.
    "fd34c1488ff88a6ffb9d95a50eaa626d39312dac",
    "ce7d2d5c563e9a2e4bd8c48ffc6eb0dba6a7d92d",
    "5d32d47fbe99ca15ee32347d74812256530df529",
    # Entry nine, WOT-2026-550c: WOT-2026-550 (9c871d20, check_ensemble_health)
    # is a new barrier, not an unblock, and landed in the flight branch without
    # the NOT_PREEXISTING_UNBLOCK marker.  Measured on 2026-12-19 over
    # origin/main..3ac84ff272dd (12 commits): `python scripts/
    # check_unblock_trace.py --range origin/main..HEAD` returned rc 1 with
    # "unclassified corrected non-declarative candidate" as the only finding.
    # Admission instead of rewriting the flight history (which would change the
    # SHA of every later commit) is an explicit user decision relayed in chat
    # (no citable messageId), recorded in the WOT-2026-550c ticket.  Not a
    # precedent: a new commit without marker must be fixed before it lands.
    "9c871d20e548136a019616271802b5ef2ea03236",
    # Entries ten and eleven: WOT-2026-239g (5a074aa6, check_pipeline_residues)
    # and WOT-2026-239e (84eaef00, check_retro_p13) are new barriers, not
    # unblocks, and landed in the flight branch without the marker.  Measured on
    # 2026-12-22 over origin/main..d3dd4e417 (21 commits): the only findings.
    # Admitted by user decision (messageId 28d3083b-aac3-4a9e-ba42-3285e124617b)
    # instead of rewriting the flight history.  Not a precedent.
    "5a074aa6b1d77bfaa30a8c26b53ea64b67f06b54",
    "84eaef003dc04b4644a26a195bde1fd092a34ba9",
)
GRANDFATHERED_COUNT = 11
DECLARATIVE_SUBJECT = re.compile(r"\b(?:hotfix|desbloqueo|unblock)\b", re.I)
TRACE_MARKER = re.compile(
    r"^\s*(?:PREEXISTING_GATE_UNBLOCK|NOT_PREEXISTING_UNBLOCK)\s*:", re.I | re.M
)


def _git(root: Path, *args: str) -> tuple[int, str]:
    """Run one read-only Git command and preserve its real return code."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        return 127, str(exc)
    return result.returncode, (result.stdout or result.stderr).strip()


def _commits(root: Path, revision_range: str) -> tuple[int, list[str], str]:
    """Return commit ids in the requested range, or a fail-closed error."""
    rc, output = _git(root, "rev-list", revision_range)
    if rc != 0:
        return rc, [], f"git rev-list {revision_range!r}: {output}"
    return 0, [line for line in output.splitlines() if line], ""


def _commit_data(root: Path, sha: str) -> tuple[int, str, list[str], str]:
    """Read one commit message and its changed paths from Git."""
    rc, message = _git(root, "show", "-s", "--format=%B", sha)
    if rc != 0:
        return rc, "", [], f"git show message {sha}: {message}"
    rc, paths = _git(
        root, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", sha
    )
    if rc != 0:
        return rc, "", [], f"git diff-tree {sha}: {paths}"
    return 0, message, paths.splitlines(), ""


def _is_guard_surface(path: str) -> bool:
    normalized = path.replace("\\", "/")
    if not normalized.endswith(".py"):
        return False
    stem = Path(normalized).stem
    return stem.startswith(GUARD_PREFIXES) and any(
        normalized == directory or normalized.startswith(f"{directory}/")
        for directory in GUARD_DIRS
    )


def _is_grandfathered(sha: str) -> bool:
    return any(sha.startswith(prefix) for prefix in GRANDFATHERED_SHAS)


def _findings_for_commit(
    sha: str, message: str, paths: list[str]
) -> tuple[bool, bool, bool, list[str]]:
    """Classify one commit and return counters plus any blocking findings."""
    subject = message.splitlines()[0] if message.splitlines() else ""
    has_trace = bool(TRACE_MARKER.search(message))
    is_grandfathered = _is_grandfathered(sha)
    is_declarative = bool(DECLARATIVE_SUBJECT.search(subject))
    findings: list[str] = []
    if is_declarative and not has_trace and not is_grandfathered:
        findings.append(f"{sha}: declarative unblock without trace")

    is_candidate = any(_is_guard_surface(path) for path in paths) and any(
        path in GATE_SURFACES for path in paths
    )
    classified = is_candidate and has_trace
    if is_candidate and not has_trace and not is_grandfathered:
        findings.append(f"{sha}: unclassified corrected non-declarative candidate")
    return is_declarative, is_candidate, classified, findings


def run_check(root: Path, revision_range: str) -> int:
    """Audit Git-derived traces and return a process-style verdict."""
    if len(GRANDFATHERED_SHAS) != GRANDFATHERED_COUNT:
        print(
            "FAIL: grandfather allowlist changed; update the closed baseline "
            "with a new measurement before running this guard."
        )
        return 1

    rc, shas, error = _commits(root, revision_range)
    if rc:
        print(f"FAIL: {error}")
        return 1

    findings: list[str] = []
    declarative = 0
    corrected_candidates = 0
    classified = 0
    for sha in shas:
        rc, message, paths, error = _commit_data(root, sha)
        if rc:
            print(f"FAIL: {error}")
            return 1
        is_declarative, is_candidate, classified_commit, commit_findings = (
            _findings_for_commit(sha, message, paths)
        )
        declarative += is_declarative
        if is_candidate:
            corrected_candidates += 1
            if classified_commit:
                classified += 1
        findings.extend(commit_findings)

    print(
        f"[unblock-trace] commits={len(shas)} declarative={declarative} "
        f"corrected_candidates={corrected_candidates} classified={classified} "
        f"cutoff_destination={CUTOFF_SHA}"
    )
    for finding in findings:
        print(f"FAIL: {finding}")
    return 1 if findings else 0


def main(argv: list[str] | None = None) -> int:
    """Parse the standalone guard CLI and return its real verdict."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--motor-root", default=str(MOTOR_ROOT))
    parser.add_argument(
        "--range",
        dest="revision_range",
        default="origin/main..HEAD",
        help="Git revision range to audit; the trigger is always derived from git log.",
    )
    args = parser.parse_args(argv)
    return run_check(Path(args.motor_root).resolve(), args.revision_range)


if __name__ == "__main__":
    raise SystemExit(main())
