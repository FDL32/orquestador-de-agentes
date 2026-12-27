import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple


DOCS_ONLY_PATTERNS = (
    ".agent/collaboration/",
    ".agent/runtime/",
    ".session/",
    "PROJECT.md",
    "AGENTS.md",
    "README.md",
    "CHANGELOG.md",
    "CREDITS.md",
    "REPOSITORY_STRUCTURE.md",
    "repomix.config.json",
)

COLLABORATION_ONLY_PATTERNS = (
    ".agent/collaboration/",
    ".agent/runtime/",
)


class CommitWindow(NamedTuple):
    """Represent the measured recent and unpublished commit windows.

    Before: ``commits`` contains git's newest-first subject records for one
        repository, while the origin reference may be unavailable.
    During: callers inspect the records without re-running git or inferring
        whether an empty result was measured.
    After: ``has_origin_main`` and the error fields distinguish an absent
        reference, a successful measurement, and a fail-closed git failure.
    """

    commits: tuple[tuple[str, str, str], ...]
    has_origin_main: bool | None
    error_reason: str | None
    error: str | None


def _run_commit_command(root: Path, args: list[str], timeout: int, run_fn):
    """Run one commit-window git command with the shared subprocess contract.

    Before: ``args`` names one git measurement and ``root`` is its repository.
    During: invokes the supplied runner with the common text and timeout options.
    After: returns the subprocess result or the caught git I/O exception.
    """
    try:
        return run_fn(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=root,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return exc


def _parse_commit_lines(stdout: str) -> list[tuple[str, str, str]]:
    """Parse oneline output while preserving each complete source line.

    Before: ``stdout`` is decoded git ``--oneline`` output.
    During: splits only on the literal newline and separates SHA from subject.
    After: returns parsed records without requiring a forty-character SHA.
    """
    records = []
    for line in stdout.split("\n"):
        if line.strip():
            sha, _, subject = line.partition(" ")
            records.append((sha, subject, line))
    return records


def _window_failure(command: str, result, origin: bool | None = None) -> CommitWindow:
    """Convert an exception or nonzero result into a fail-closed window.

    Before: ``command`` identifies the exact git log or rev-parse operation.
    During: maps exceptions and nonzero statuses to the public error contract.
    After: returns an empty, explicitly unmeasured commit window.
    """
    if isinstance(result, (OSError, subprocess.TimeoutExpired)):
        return CommitWindow((), origin, "git_log_failed", f"{command} failed: {result}")
    reason = (
        "git_rev_parse_nonzero" if command == "git rev-parse" else "git_log_nonzero"
    )
    return CommitWindow(
        (), origin, reason, f"{command} returned {result.returncode}: {result.stderr}"
    )


def _merge_commit_records(
    recent: list[tuple[str, str, str]], unpublished: list[tuple[str, str, str]]
) -> tuple[tuple[str, str, str], ...]:
    """Merge two newest-first windows without repeating a SHA.

    Before: both input lists are ordered newest first.
    During: keeps the first occurrence of each SHA.
    After: returns the unique combined tuple in measurement order.
    """
    seen: set[str] = set()
    merged = []
    for record in recent + unpublished:
        if record[0] not in seen:
            seen.add(record[0])
            merged.append(record)
    return tuple(merged)


def recent_and_unpublished_commits(
    root: Path, *, n: int = 20, timeout: int = 10, run_fn=None
) -> CommitWindow:
    """Measure recent commits and the unpublished ``origin/main..HEAD`` range.

    Before: ``root`` is an independent git repository and ``n`` is the recent
        commit window to inspect.
    During: runs the recent log, verifies ``origin/main``, and when present
        runs the unpublished log in that exact order.
    After: returns unique newest-first ``(sha, subject, line)`` records, or an
        empty commit set plus a fail-closed reason when git could not measure
        one of the required commands.
    """
    run = run_fn or subprocess.run
    git_exec = shutil.which("git") or "git"
    recent = _run_commit_command(
        root,
        [
            git_exec,
            "log",
            "--oneline",
            "--no-abbrev-commit",
            "--no-decorate",
            "--no-color",
            f"-{n}",
        ],
        timeout,
        run,
    )
    if (
        isinstance(recent, (OSError, subprocess.TimeoutExpired))
        or recent.returncode != 0
    ):
        return _window_failure(f"git log -{n}", recent)

    commits = _parse_commit_lines(recent.stdout)
    origin = _run_commit_command(
        root, [git_exec, "rev-parse", "--verify", "-q", "origin/main"], timeout, run
    )
    if isinstance(origin, (OSError, subprocess.TimeoutExpired)):
        return _window_failure("git rev-parse", origin)
    if origin.returncode == 1:
        return CommitWindow(tuple(commits), False, None, None)
    if origin.returncode != 0:
        return _window_failure("git rev-parse", origin)

    unpublished = _run_commit_command(
        root,
        [
            git_exec,
            "log",
            "--oneline",
            "--no-abbrev-commit",
            "--no-decorate",
            "--no-color",
            "origin/main..HEAD",
        ],
        timeout,
        run,
    )
    if (
        isinstance(unpublished, (OSError, subprocess.TimeoutExpired))
        or unpublished.returncode != 0
    ):
        return _window_failure("git log origin/main..HEAD", unpublished, True)
    return CommitWindow(
        _merge_commit_records(commits, _parse_commit_lines(unpublished.stdout)),
        True,
        None,
        None,
    )


def _path_matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    normalized = path.replace("\\", "/")
    return any(pattern in normalized for pattern in patterns)


def _run_git_cmd(args: list[str], cwd: Path) -> set[str]:
    try:
        args_copy = args.copy()
        args_copy[0] = shutil.which(args_copy[0]) or args_copy[0]
        result = subprocess.run(  # noqa: S603
            args_copy, capture_output=True, text=True, cwd=cwd, timeout=10
        )
        if result.returncode == 0:
            return {
                line.strip().replace("\\", "/")
                for line in result.stdout.strip().split("\n")
                if line.strip() and not line.strip().startswith("commit ")
            }
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return set()


def _own_git_root(root: Path | None) -> Path | None:
    """Return `root` only if it carries its OWN .git; otherwise None.

    Git resolves a repository by walking UP from cwd. A directory that sits inside
    the real repo but has no .git of its own therefore answers for the REAL repo --
    and pytest's `tmp_path` lands exactly there in this project. Running git from
    such a root silently reports the developer's working tree, so a "hermetic" test
    ends up asserting against whatever happens to be dirty (WOT-2026-020r).

    `.git` is a FILE in a linked worktree (`_dev` is one), so the predicate is
    existence, not is_dir().

    The guard is `not root`, not `root is None`: the function it replaced in
    motor_uncommitted_productive read `if not motor_root or not (...).exists()`, so an
    empty/falsy root returned [] instead of raising. `root is None` silently dropped
    that branch -- `_own_git_root("")` would do `"" / ".git"` and raise TypeError where
    the old code returned []. No caller passes a falsy root today (all pass Path|None),
    so it was unreachable; it is still a behaviour I removed by accident, not by choice.
    A Path is never falsy (Path("") is Path(".")), so this only catches ""/0/None.
    """
    if not root:
        return None
    return root if (root / ".git").exists() else None


def motor_uncommitted_productive(motor_root: Path) -> list[str]:
    """Return list of uncommitted productive files in motor_root.

    Only considers working tree and staged changes (git diff + git diff --cached).
    Does NOT include recently committed files — that is what distinguishes this
    from resolve_evidence()["motor_productive"] which can include git log results.

    Returns sorted list of file paths (normalized with forward slashes) that are
    not docs-only or collaboration-only. Empty list means no uncommitted productive
    changes.
    """
    motor_root = _own_git_root(motor_root)
    if motor_root is None:
        return []

    files = set()
    files |= _run_git_cmd(["git", "diff", "--name-only"], motor_root)
    files |= _run_git_cmd(["git", "diff", "--cached", "--name-only"], motor_root)
    files |= _run_git_cmd(
        ["git", "ls-files", "--others", "--exclude-standard"], motor_root
    )

    productive = sorted(
        f for f in files if not _path_matches_any(f, DOCS_ONLY_PATTERNS)
    )
    return productive


def _ticket_commits_by_root(
    motor_root: Path | None, project_root: Path | None, ticket_id: str
) -> tuple[dict[Path, tuple[str, ...]], bool]:
    """Measure each distinct root and retain matching SHAs for that root.

    Before: roots are normalized repository paths and ``ticket_id`` is the
        subject marker to locate.
    During: measures each unique root in motor-then-destination order.
    After: returns matching SHAs by owning root and whether any were found.
    """
    roots = []
    for root in (motor_root, project_root):
        if root is not None and root not in roots:
            roots.append(root)
    matching_by_root: dict[Path, tuple[str, ...]] = {}
    for root in roots:
        window = recent_and_unpublished_commits(root)
        if window.error_reason:
            print(
                f"AVISO evidence: {root}: {window.error_reason}: {window.error}",
                file=sys.stderr,
            )
            continue
        matching = tuple(
            sha for sha, _subject, line in window.commits if ticket_id in line
        )
        if matching:
            matching_by_root[root] = matching
    return matching_by_root, bool(matching_by_root)


def _git_files_for_commits(root: Path, shas: tuple[str, ...]) -> set[str]:
    """Read only the named commits' files with ``--no-walk``.

    Before: ``root`` owns the commits and ``shas`` are ticket-matching commits.
    During: prevents git from walking ancestors, so an old unrelated file is
        not attributed to the ticket commit.
    After: returns the normalized file set named by exactly those commits.
    """
    return _run_git_cmd(
        ["git", "log", "--no-walk", "--name-only", "--format=", *shas], root
    )


def resolve_evidence(
    motor_root: Path, project_root: Path, ticket_id: str | None = None
) -> dict:
    """Resolve implementation evidence from motor and destination repositories.

    Extracts working tree, staged, and recently committed files. Always includes
    recent commits (fixes WT-2026-225a where a dirty working tree would hide valid
    ticket commits). When a ticket
    is supplied, it also includes files from every matching commit in the
    recent and unpublished commit windows of the root that owns that commit.

    Both roots are normalized up front: a root without its own .git is dropped, so
    no git command below can walk UP into the enclosing real repo (WOT-2026-020r).
    This must happen BEFORE the first git call -- `git log --oneline -20` walks up
    just as readily as `git diff` does.
    """
    motor_root = _own_git_root(motor_root)
    project_root = _own_git_root(project_root)

    motor_files_set = set()
    dest_files_set = set()

    has_ticket_commit = False
    ticket_commits_by_root: dict[Path, tuple[str, ...]] = {}
    if ticket_id:
        ticket_commits_by_root, has_ticket_commit = _ticket_commits_by_root(
            motor_root, project_root, ticket_id
        )

    if motor_root:
        motor_files_set |= _run_git_cmd(["git", "diff", "--name-only"], motor_root)
        motor_files_set |= _run_git_cmd(
            ["git", "diff", "--cached", "--name-only"], motor_root
        )
        if not ticket_id or has_ticket_commit:
            motor_files_set |= _run_git_cmd(
                ["git", "log", "-10", "--name-only", "--format="], motor_root
            )
        if motor_root in ticket_commits_by_root:
            motor_files_set |= _git_files_for_commits(
                motor_root, ticket_commits_by_root[motor_root]
            )

    if project_root:
        dest_files_set |= _run_git_cmd(["git", "diff", "--name-only"], project_root)
        dest_files_set |= _run_git_cmd(
            ["git", "diff", "--cached", "--name-only"], project_root
        )
        if not ticket_id or has_ticket_commit:
            dest_files_set |= _run_git_cmd(
                ["git", "log", "-10", "--name-only", "--format="], project_root
            )
        if project_root in ticket_commits_by_root:
            dest_files_set |= _git_files_for_commits(
                project_root, ticket_commits_by_root[project_root]
            )

    # If roots are the same, dest files will overlap exactly with motor files, which is fine
    motor_files = sorted(motor_files_set)
    destination_files = sorted(dest_files_set)

    all_files = sorted(motor_files_set | dest_files_set)

    docs_only = [f for f in all_files if _path_matches_any(f, DOCS_ONLY_PATTERNS)]
    productive = [f for f in all_files if not _path_matches_any(f, DOCS_ONLY_PATTERNS)]

    motor_productive = [
        f for f in motor_files if not _path_matches_any(f, DOCS_ONLY_PATTERNS)
    ]
    dest_productive = [
        f for f in destination_files if not _path_matches_any(f, DOCS_ONLY_PATTERNS)
    ]

    collab_only = (
        all(_path_matches_any(f, COLLABORATION_ONLY_PATTERNS) for f in all_files)
        if all_files
        else False
    )

    return {
        "motor_files": motor_files,
        "destination_files": destination_files,
        "all_files": all_files,
        "docs_only_files": docs_only,
        "productive_files": productive,
        "is_docs_only": bool(all_files) and not bool(productive),
        "is_collaboration_only": bool(all_files) and collab_only,
        "motor_productive": motor_productive,
        "dest_productive": dest_productive,
        "has_motor_evidence": bool(motor_productive),
        "has_destination_productive": bool(dest_productive),
        "has_productive_evidence": bool(productive),
        "has_ticket_commit": has_ticket_commit,
        "sources_used": ["working_tree", "staged", "recent_commits"],
    }
