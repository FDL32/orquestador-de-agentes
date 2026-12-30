"""Tests for pre_handoff_guard.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).parent.parent / "scripts" / "pre_handoff_guard.py"


def init_git_repo(repo_path: Path) -> None:
    """Initialize a git repository with initial commit."""
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )
    # Create initial commit
    (repo_path / "README.md").write_text("# Test Repo")
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial commit"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )


def commit_ticket_marker(repo_path: Path, ticket_id: str) -> None:
    """Create a commit whose message names the ticket (WOT-2026-010i).

    The commit-visible barrier requires a repo_motor commit naming the active
    ticket for code/mixed handoffs. Tests that drive run_guard end-to-end with
    a code deliverable_type must therefore have such a commit, mirroring real
    handoff flow where the Builder commits productive work before --mark-ready.
    """
    marker = repo_path / f".ticket_marker_{ticket_id}.txt"
    marker.write_text(f"productive change for {ticket_id}\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", marker.name], cwd=repo_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", f"{ticket_id}: productive change"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )


def create_checkpoint_tag(repo_path: Path, tag_name: str) -> None:
    """Create an annotated checkpoint tag."""
    subprocess.run(
        ["git", "tag", "-a", tag_name, "-m", "Test checkpoint"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )


def create_checkpoint_tag_at(repo_path: Path, tag_name: str, commit_sha: str) -> None:
    """Create an annotated checkpoint tag pointing at a specific commit."""
    subprocess.run(
        ["git", "tag", "-a", tag_name, commit_sha, "-m", "Test checkpoint"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )


def write_green_last_run(repo_path: Path, ticket_id: str | None = None) -> None:
    """Write a fresh-green last-run.json so the WOT-2026-010c gate passes.

    Required precondition for any guard test that expects valid=True: the
    canonical-suite gate demands status==finished + exit_code==0 +
    tested_commit_sha==HEAD. Writes it against the repo's current HEAD.

    WOT-2026-010i: when ``ticket_id`` is given, also lands a commit naming the
    ticket BEFORE capturing HEAD, so the commit-visible barrier is satisfied
    and the subsequent M3 checkpoint still aligns to the final HEAD.
    """
    if ticket_id is not None:
        commit_ticket_marker(repo_path, ticket_id)

    # Replicate the motor .gitignore so the ephemeral artifact does not dirty
    # the handoff tree (the real motor ignores .agent/runtime/pytest-safe/).
    # Commit the .gitignore first so HEAD reflects a clean tree, then write the
    # last-run.json (now ignored) against that committed HEAD.
    gitignore = repo_path / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if "pytest-safe" not in existing:
        gitignore.write_text(
            existing + "\n.agent/runtime/pytest-safe/\n", encoding="utf-8"
        )
        subprocess.run(["git", "add", ".gitignore"], cwd=repo_path, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "ignore pytest-safe runtime"],
            cwd=repo_path,
            capture_output=True,
        )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_path,
        capture_output=True,
        text=True,
    ).stdout.strip()
    d = repo_path / ".agent" / "runtime" / "pytest-safe"
    d.mkdir(parents=True, exist_ok=True)
    (d / "last-run.json").write_text(
        json.dumps(
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": head,
                "level": "all",
                "args_mode": "default_discovery",
            }
        ),
        encoding="utf-8",
    )


def history_repo(
    path: Path, commits: list[tuple[str | bytes, dict[str, bytes]]]
) -> list[str]:
    """Build a fast-import history for WOT-2026-099a mechanism tests."""
    path.mkdir(parents=True, exist_ok=True)
    payload = bytearray(b"commit refs/heads/main\nmark :1\n")
    payload += b"author Test User <test@example.com> 1700000000 +0000\n"
    payload += b"committer Test User <test@example.com> 1700000000 +0000\n"
    payload += b"data 8\ninitial\n"
    payload += b"M 100644 inline README.md\ndata 3\nini\n"
    mark = 1
    for subject, files in commits:
        mark += 1
        subject_bytes = (
            subject if isinstance(subject, bytes) else subject.encode("utf-8")
        )
        payload += f"commit refs/heads/main\nmark :{mark}\n".encode()
        payload += b"author Test User <test@example.com> 1700000000 +0000\n"
        payload += b"committer Test User <test@example.com> 1700000000 +0000\n"
        message = subject_bytes + b"\n"
        payload += f"data {len(message)}\n".encode() + message
        payload += f"from :{mark - 1}\n".encode()
        for name, content in files.items():
            path_bytes = name.encode("utf-8")
            payload += b"M 100644 inline " + path_bytes + b"\ndata "
            payload += str(len(content)).encode() + b"\n" + content + b"\n"
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "fast-import", "--quiet"],
        input=bytes(payload),
        check=True,
    )
    subprocess.run(["git", "-C", str(path), "reset", "-q", "--hard"], check=True)
    result = subprocess.run(
        ["git", "-C", str(path), "rev-list", "--reverse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in result.stdout.split("\n") if line][1:]


def first_commit(repo: Path) -> str:
    """Return the initial commit for WOT-2026-099a origin setup."""
    return subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--max-parents=0", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def set_origin_main(repo: Path, sha: str) -> None:
    """Point origin/main at a known commit for WOT-2026-099a tests."""
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", sha],
        check=True,
    )


class TestPreHandoffGuard:
    """Tests for pre_handoff_guard.py script."""

    def test_guard_passes_clean_tree_with_m3(self, tmp_path: Path) -> None:
        """Guard should pass when tree is clean and M3 checkpoint exists."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create work_plan.md with Files Likely Touched
        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        work_plan = collab_dir / "work_plan.md"
        work_plan.write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n"
        )

        # Commit the .agent directory so it's not untracked
        subprocess.run(
            ["git", "add", ".agent"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add .agent directory"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create M3 checkpoint on HEAD after all commits
        write_green_last_run(repo, ticket_id="WP-2026-167")
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output["valid"] is True
        assert output["dirty_tree"] is False
        assert output["missing_checkpoint"] is False
        assert output["checkpoint_misaligned"] is False

    def test_guard_fails_missing_m3(self, tmp_path: Path) -> None:
        """Guard should fail when M3 checkpoint is missing."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create work_plan.md
        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        work_plan = collab_dir / "work_plan.md"
        work_plan.write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n"
        )

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 1
        output = json.loads(result.stdout)
        assert output["valid"] is False
        assert output["missing_checkpoint"] is True
        assert output["checkpoint_misaligned"] is False

    def test_guard_fails_misaligned_checkpoint(self, tmp_path: Path) -> None:
        """Guard should fail when M3 checkpoint exists but does not point to HEAD."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create M3 checkpoint on current HEAD (initial commit)
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        # Make a new commit so the checkpoint tag no longer points to HEAD
        (repo / "new_file.txt").write_text("new content")
        subprocess.run(
            ["git", "add", "new_file.txt"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Second commit"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create work_plan.md
        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        work_plan = collab_dir / "work_plan.md"
        work_plan.write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n"
        )

        # Commit work_plan so tree is clean
        subprocess.run(
            ["git", "add", ".agent"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add .agent directory"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 1
        output = json.loads(result.stdout)
        assert output["valid"] is False
        assert output["missing_checkpoint"] is False
        assert output["checkpoint_misaligned"] is True
        assert output["checkpoint_tag"] == "checkpoint/review-WP-2026-167"

    def test_guard_fails_dirty_tree(self, tmp_path: Path) -> None:
        """Guard should fail when tree has uncommitted changes."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create M3 checkpoint
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        # Create uncommitted change
        (repo / "dirty_file.txt").write_text("dirty content")
        subprocess.run(
            ["git", "add", "dirty_file.txt"], cwd=repo, check=True, capture_output=True
        )

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 1
        output = json.loads(result.stdout)
        assert output["valid"] is False
        assert output["dirty_tree"] is True
        assert "dirty_file.txt" in output["dirty_files"]

    def test_dirty_tree_human_output_lists_all_fix_paths_and_json_is_unchanged(
        self, tmp_path: Path
    ) -> None:
        """Human dirty-tree output lists alternatives without changing JSON."""
        repo = tmp_path / "repo"
        init_git_repo(repo)
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")
        (repo / "dirty_file.txt").write_text("dirty content")
        subprocess.run(
            ["git", "add", "dirty_file.txt"], cwd=repo, check=True, capture_output=True
        )

        command = [
            sys.executable,
            str(SCRIPT_PATH),
            "--project-root",
            str(repo),
            "--ticket-id",
            "WP-2026-167",
        ]
        json_result = subprocess.run(
            [*command, "--json"], capture_output=True, text=True, cwd=repo
        )
        human_result = subprocess.run(command, capture_output=True, text=True, cwd=repo)

        expected = {
            "valid": False,
            "dirty_tree": True,
            "missing_checkpoint": False,
            "checkpoint_misaligned": False,
            "uncommitted_work_plan": False,
            "work_plan_guard_error": None,
            "canonical_suite": {
                "canonical_suite_required": True,
                "last_run_json": "<TMP>/.agent/runtime/pytest-safe/last-run.json",
                "remediation": "Run the canonical suite from repo_motor and commit first: python scripts/run_pytest_safe.py  (read the tail and confirm '0 failed'); then retry --mark-ready. Log: .agent/runtime/pytest-safe/last-run.log",
                "reason": "last_run_missing",
                "canonical_suite_error": "No last-run.json: run_pytest_safe has not run for this commit.",
            },
            "dirty_files": ["dirty_file.txt"],
            "scope_discrepancy": [],
            "checkpoint_tag": "checkpoint/review-WP-2026-167",
            "ticket_id": "WP-2026-167",
            "cross_root_contamination": [],
            "excluded_operational": [],
            "forbidden_surface_violation": [],
            "commit_visible": {
                "commit_visible_required": True,
                "ticket_id": "WP-2026-167",
                "remediation": "Commit the productive change in repo_motor with WP-2026-167 in the message before handoff, e.g. git commit -m 'WP-2026-167: <change>'. If the delivery legitimately has no code commit, the ticket type should not be code/mixed.",
                "reason": "no_visible_commit",
                "commit_visible_error": "No commit in the last 20 repo_motor commits names WP-2026-167 (origin/main not found: unpublished range not checked): a code/mixed packet must carry a visible productive commit.",
            },
            "pending_stash": [],
            "delivery_authority": "repo_motor",
            "delivery_authority_reason": "work_plan_unreadable",
        }
        actual = json.loads(json_result.stdout)
        actual["canonical_suite"]["last_run_json"] = (
            "<TMP>/.agent/runtime/pytest-safe/last-run.json"
        )

        assert json_result.returncode == 1
        assert human_result.returncode == 1
        assert actual == expected

        output = human_result.stdout
        assert "  - Dirty tree: dirty_file.txt" in output
        fix_start = output.index("    Fix: (i)")
        fix_block = output[fix_start:]
        assert "(i) commitear si el cambio pertenece al ticket" in fix_block
        assert "(ii) limpiar o ignorar si es basura local" in fix_block
        option_iii_start = fix_block.index("(iii)")
        option_ii_start = fix_block.index("(ii)")
        option_ii = fix_block[option_ii_start:option_iii_start]
        assert ".gitignore" in option_ii
        assert "WORKSPACE_EXCLUDED_PREFIXES" in option_ii
        option_iii = fix_block[option_iii_start:]
        assert "preexistente" in option_iii
        assert "no versionable" in option_iii
        assert "gate obligatorio" in option_iii
        assert ".git/info/exclude" in option_iii
        assert "preexisting_gate_unblock" in option_iii
        assert "--require-write" in option_iii
        assert "prompts/_shared/finding_triage_protocol.md" in option_iii

    def test_clean_tree_human_output_has_no_dirty_tree_fix_block(
        self, tmp_path: Path
    ) -> None:
        """The dirty-tree Fix block is absent when the tree is clean."""
        repo = tmp_path / "repo"
        init_git_repo(repo)
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 1
        assert "  - Dirty tree:" not in result.stdout
        assert "preexisting_gate_unblock" not in result.stdout

    def test_guard_fails_dirty_tree_even_when_file_is_in_scope(
        self, tmp_path: Path
    ) -> None:
        """Guard should block when a tracked in-scope file is modified."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        work_plan = collab_dir / "work_plan.md"
        work_plan.write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n"
        )

        subprocess.run(
            ["git", "add", ".agent"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add .agent directory"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        src_dir = repo / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        module = src_dir / "module.py"
        module.write_text("# Module in scope")
        subprocess.run(
            ["git", "add", "src/module.py"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add module"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        module.write_text("# Module updated")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 1
        output = json.loads(result.stdout)
        assert output["valid"] is False
        assert output["dirty_tree"] is True
        assert str(Path("src") / "module.py") in output["dirty_files"]

    def test_guard_ignores_live_surfaces(self, tmp_path: Path) -> None:
        """Guard should not flag live surfaces as dirty files."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create live surface files
        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        (collab_dir / "TURN.md").write_text("# Turn")
        (collab_dir / "STATE.md").write_text("# State")
        (collab_dir / "execution_log.md").write_text("# Execution Log")

        # Add them to git
        subprocess.run(
            ["git", "add", "."],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add live surfaces"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create M3 checkpoint on HEAD after all commits
        write_green_last_run(repo, ticket_id="WP-2026-167")
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        # Modify them (should be ignored by guard)
        (collab_dir / "TURN.md").write_text("# Turn updated")
        (collab_dir / "STATE.md").write_text("# State updated")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        # Should pass because live surfaces are excluded
        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output["valid"] is True
        assert output["dirty_tree"] is False
        assert output["checkpoint_misaligned"] is False

    def test_guard_ignores_session_close_report(self, tmp_path: Path) -> None:
        """Guard should ignore the runtime session close report."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        work_plan = collab_dir / "work_plan.md"
        work_plan.write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n"
        )

        report_dir = repo / ".agent" / "runtime" / "memory"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "session_close_report.md").write_text("# Session Close Report")

        subprocess.run(
            ["git", "add", ".agent"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add agent scaffolding"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create M3 checkpoint on HEAD after all commits
        write_green_last_run(repo, ticket_id="WP-2026-167")
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        (report_dir / "session_close_report.md").write_text(
            "# Session Close Report\n\n**Generated:** 2026-05-29 12:40:00 UTC\n",
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output["valid"] is True
        assert output["dirty_tree"] is False
        assert output["checkpoint_misaligned"] is False

    def test_guard_reports_scope_discrepancy_non_blocking(self, tmp_path: Path) -> None:
        """Guard should report scope discrepancy in addition to blocking dirty tree."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create M3 checkpoint
        write_green_last_run(repo, ticket_id="WP-2026-167")
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        # Create work_plan.md with limited scope
        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        work_plan = collab_dir / "work_plan.md"
        work_plan.write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n"
        )

        # Commit the .agent directory so it's not untracked
        subprocess.run(
            ["git", "add", ".agent"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add .agent directory"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create file in scope
        src_dir = repo / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "module.py").write_text("# Module in scope")

        # Create file out of scope
        (repo / "out_of_scope.txt").write_text("out of scope")

        # Add and commit in-scope file
        subprocess.run(
            ["git", "add", "src/module.py"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add module"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Modify both files
        (src_dir / "module.py").write_text("# Module updated")
        (repo / "out_of_scope.txt").write_text("out of scope updated")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        # Should block because any uncommitted change makes the tree dirty.
        assert result.returncode == 1
        output = json.loads(result.stdout)
        assert output["valid"] is False
        assert output["dirty_tree"] is True
        assert "out_of_scope.txt" in output["scope_discrepancy"]

    def test_guard_non_git_repo(self, tmp_path: Path) -> None:
        """Guard should pass with warning for non-git repos."""
        repo = tmp_path / "repo"
        repo.mkdir(parents=True, exist_ok=True)

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output["valid"] is True
        assert "warnings" in output

    def test_guard_ignores_project_md_live_surface(self, tmp_path: Path) -> None:
        """Guard should not flag PROJECT.md changes as dirty tree.

        WP-2026-172: PROJECT.md is a live surface that gets updated during
        the operational cycle and should not block --mark-ready.
        """
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create and commit PROJECT.md
        (repo / "PROJECT.md").write_text("# Project\ntest content\n")
        subprocess.run(
            ["git", "add", "PROJECT.md"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add PROJECT.md"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create M3 checkpoint
        write_green_last_run(repo, ticket_id="WP-2026-172")
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-172")

        # Modify PROJECT.md (simulating operational cycle update)
        (repo / "PROJECT.md").write_text(
            "# Project\n**Version:** v9.14.1\n**State:** UPDATED\n"
        )

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-172",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        # Should pass because PROJECT.md is a live surface
        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output["valid"] is True
        assert output["dirty_tree"] is False
        assert output["checkpoint_misaligned"] is False

    def test_guard_ignores_gitignored_files(self, tmp_path: Path) -> None:
        """Guard should ignore files that are in .gitignore."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create .gitignore
        (repo / ".gitignore").write_text("*.log\n__pycache__/\n")

        # Commit .gitignore first
        subprocess.run(
            ["git", "add", ".gitignore"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add .gitignore"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create M3 checkpoint on HEAD after all commits
        write_green_last_run(repo, ticket_id="WP-2026-167")
        create_checkpoint_tag(repo, "checkpoint/review-WP-2026-167")

        # Create ignored files
        (repo / "debug.log").write_text("log content")
        pycache = repo / "__pycache__"
        pycache.mkdir(parents=True, exist_ok=True)
        (pycache / "module.pyc").write_text("cached")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WP-2026-167",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        # Should pass because ignored files don't count
        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output["valid"] is True
        assert output["dirty_tree"] is False
        assert output["checkpoint_misaligned"] is False

    def test_guard_ignores_tracked_last_run_seal(self, tmp_path: Path) -> None:
        """WOT-2026-073e (Pieza a): a COMMITTED last-run.json must not appear
        in dirty_files. The seal is a live surface of the pre-handoff guard.

        The fixture COMMITS the seal, creates the M3 tag, REWRITES the seal,
        and calls run_guard: the seal must NOT appear in dirty_files and
        dirty_tree must be False. Control: test_guard_fails_dirty_tree must
        still fail (negative control).
        """
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        from pre_handoff_guard import run_guard

        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create and commit .agent directory
        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# Work Plan\n\n"
            "## Metadata\n"
            "- **delivery_authority:** repo_destino\n"
            "- **deliverable_type:** code\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add .agent"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create the seal directory + seal file, then commit
        seal_dir = repo / ".agent" / "runtime" / "pytest-safe"
        seal_dir.mkdir(parents=True, exist_ok=True)
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
        ).stdout.strip()
        (seal_dir / "last-run.json").write_text(
            json.dumps(
                {
                    "status": "finished",
                    "exit_code": 0,
                    "tested_commit_sha": head_sha,
                    "level": "all",
                    "args_mode": "default_discovery",
                }
            ),
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "add", ".agent/runtime"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add last-run seal"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        commit_ticket_marker(repo, "WOT-2026-TEST")

        # NOW capture HEAD (after seal + ticket commits) for the seal
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
        ).stdout.strip()
        (seal_dir / "last-run.json").write_text(
            json.dumps(
                {
                    "status": "finished",
                    "exit_code": 0,
                    "tested_commit_sha": head_sha,
                    "level": "all",
                    "args_mode": "default_discovery",
                }
            ),
            encoding="utf-8",
        )

        # Create M3 checkpoint on FINAL HEAD
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-TEST")

        # Rewrite the seal (now dirty)
        (seal_dir / "last-run.json").write_text(
            json.dumps(
                {
                    "status": "finished",
                    "exit_code": 0,
                    "tested_commit_sha": head_sha,
                    "level": "all",
                    "args_mode": "default_discovery",
                    "audit_state_pre": {
                        "head": head_sha,
                        "status_entries": 0,
                        "head_reflog_len": 0,
                    },
                }
            ),
            encoding="utf-8",
        )

        result = run_guard(repo, "WOT-2026-TEST", motor_root=repo)

        assert result["valid"] is True, f"expected valid, got: {result}"
        assert result["dirty_tree"] is False, (
            f"expected dirty_tree=False, got: {result}"
        )
        assert (
            ".agent/runtime/pytest-safe/last-run.json" not in result["dirty_files"]
        ), f"last-run.json must not appear in dirty_files: {result['dirty_files']}"


class TestWorkPlanCommitGuard:
    """Integration tests for WOT-2026-009g: work_plan.md must be committed at handoff.

    Uses run_guard() directly (not CLI) so tests do not depend on motor_checkpoint
    being importable from the script's sys.path - the function path is what matters.
    """

    def test_guard_fails_when_work_plan_uncommitted(self, tmp_path: Path) -> None:
        """Barrier 008b: work_plan.md modified (not committed) must block guard.

        Before fix: work_plan.md was in LIVE_SURFACES_REL and skipped by
        dirty-tree check -> guard returned valid=True (false green).
        After fix: assert_work_plan_committed detects it -> valid=False,
        uncommitted_work_plan=True.
        """
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        from pre_handoff_guard import run_guard

        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create and commit work_plan.md
        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        wp = collab / "work_plan.md"
        wp.write_text("# Work Plan\n- deliverable_type: code\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add work_plan"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-TEST")

        # Simulate 008b incident: modify work_plan.md without committing
        wp.write_text("# Updated plan - NOT committed\n")

        result = run_guard(repo, "WOT-2026-TEST", motor_root=repo)

        assert result["valid"] is False
        assert result.get("uncommitted_work_plan") is True

    def test_guard_passes_when_work_plan_committed(self, tmp_path: Path) -> None:
        """Control: work_plan.md committed + clean tree -> guard passes."""
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        from pre_handoff_guard import run_guard

        repo = tmp_path / "repo"
        init_git_repo(repo)

        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        wp = collab / "work_plan.md"
        wp.write_text("# Work Plan\n- deliverable_type: code\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add work_plan"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        write_green_last_run(repo, ticket_id="WOT-2026-TEST")
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-TEST")

        result = run_guard(repo, "WOT-2026-TEST", motor_root=repo)

        assert result["valid"] is True
        assert result.get("uncommitted_work_plan") is False

    def test_guard_blocks_uncommitted_archive_rename(self, tmp_path: Path) -> None:
        """WOT-2026-010u: an uncommitted archival rename (closed AUDIT_ moved to
        _archive/plan_audit/ without committing) blocks the handoff guard itself,
        not only the pre-push hygiene check. This is the contract requirement:
        block at the cierre/handoff that causes the limbo."""
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        from pre_handoff_guard import run_guard

        repo = tmp_path / "repo"
        init_git_repo(repo)
        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        wp = collab / "work_plan.md"
        wp.write_text("# Work Plan\n- deliverable_type: code\n")
        # A previously-closed ticket's audit artifact, committed so a later move
        # shows up as a delete.
        audit = collab / "AUDIT_WOT-2026-PREV.md"
        audit.write_text("prev audit\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "seed"], cwd=repo, check=True, capture_output=True
        )
        write_green_last_run(repo, ticket_id="WOT-2026-TEST")
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-TEST")

        # Simulate the archiver: move into _archive/plan_audit/ WITHOUT committing.
        archive_dir = collab / "_archive" / "plan_audit"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "AUDIT_WOT-2026-PREV.md").write_text(audit.read_text())
        audit.unlink()

        result = run_guard(repo, "WOT-2026-TEST", motor_root=repo)

        assert result["valid"] is False
        diag = result.get("archive_rename_uncommitted")
        assert diag, "guard must report the uncommitted archival rename"
        blob = " ".join(diag)
        assert "archive_rename_uncommitted" in blob
        assert "AUDIT_WOT-2026-PREV.md" in blob

    def test_guard_passes_live_surfaces_dirty_work_plan_committed(
        self, tmp_path: Path
    ) -> None:
        """Non-regression: work_plan.md committed + STATE/TURN dirty -> still passes."""
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        from pre_handoff_guard import run_guard

        repo = tmp_path / "repo"
        init_git_repo(repo)

        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        wp = collab / "work_plan.md"
        wp.write_text("# Work Plan\n- deliverable_type: code\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add work_plan"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        write_green_last_run(repo, ticket_id="WOT-2026-TEST")
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-TEST")

        # Dirty live surfaces (must not cause failure)
        (collab / "STATE.md").write_text("ACTIVE_TICKET: TEST\n")
        (collab / "TURN.md").write_text("# TURN\nROL: BUILDER\n")

        result = run_guard(repo, "WOT-2026-TEST", motor_root=repo)

        assert result["valid"] is True, (
            f"Live-surface dirty must not block when work_plan.md is committed. "
            f"result={result}"
        )
        assert result.get("uncommitted_work_plan") is False

    def test_guard_fails_closed_when_helper_raises(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Fail-closed: if assert_work_plan_committed raises, run_guard must BLOCK.

        A broken guard must never become a silent pass - that would reopen the
        008b false green. Monkeypatch the helper to raise and confirm run_guard
        returns valid=False with a work_plan_guard_error diagnostic.
        """
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard
        from pre_handoff_guard import run_guard

        repo = tmp_path / "repo"
        init_git_repo(repo)

        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        wp = collab / "work_plan.md"
        wp.write_text("# Work Plan\n- deliverable_type: code\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add work_plan"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-TEST")

        # Force the helper to raise, simulating API drift / bug.
        class _BrokenModule:
            @staticmethod
            def assert_work_plan_committed(**_kwargs):
                raise RuntimeError("simulated guard failure")

        monkeypatch.setattr(
            pre_handoff_guard, "_import_motor_checkpoint", lambda: _BrokenModule()
        )

        result = run_guard(repo, "WOT-2026-TEST", motor_root=repo)

        assert result["valid"] is False, (
            "Fail-closed: a raising helper must block the handoff, not pass. "
            f"result={result}"
        )
        assert result.get("work_plan_guard_error"), (
            "Expected work_plan_guard_error diagnostic when helper raises."
        )


class TestCrossRootGuardFailClosedWOT2026264b:
    """WOT-2026-264b: barrier 6 must fail closed on guard exceptions.

    Before: destination and motor are separate real git repositories with a
        committed plan and all handoff prerequisites prepared.
    During: inject an exception in either barrier-6 dependency, or exercise
        the healthy and contamination paths.
    After: dependency failures block with ``cross_root_guard_error`` while
        healthy results preserve the existing contamination contract.
    """

    TICKET = "WOT-2026-TEST"

    @staticmethod
    def _import_guard():
        """Before: the guard script is not necessarily on ``sys.path``.

        During: add the script directory and import the production module.
        After: return the module used by ``run_guard`` tests.
        """
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    def _repos(self, tmp_path: Path) -> tuple[Path, Path]:
        """Before: receive an empty temporary directory.

        During: create two git repos and commit a destination work plan that
        declares ``repo_destino`` as delivery authority.
        After: return ``(project_root, motor_root)`` ready for ``run_guard``.
        """
        project_root = tmp_path / "destino"
        motor_root = tmp_path / "motor"
        init_git_repo(project_root)
        init_git_repo(motor_root)

        collab = project_root / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# Work Plan\n\n## Metadata\n"
            "- **delivery_authority:** repo_destino\n"
            "- **deliverable_type:** documentation\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "add", "."], cwd=project_root, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "Add work plan"],
            cwd=project_root,
            check=True,
            capture_output=True,
        )
        write_green_last_run(project_root, ticket_id=self.TICKET)
        create_checkpoint_tag(project_root, f"checkpoint/review-{self.TICKET}")
        return project_root, motor_root

    def test_import_scope_gate_exception_is_fail_closed(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: ``_import_scope_gate`` raises during barrier 6.

        During: isolate earlier scope consumers and run the real reciprocal
        isolation branch.
        After: the guard is invalid and records the fail-closed diagnostic.
        """
        pre_handoff_guard = self._import_guard()
        project_root, motor_root = self._repos(tmp_path)

        monkeypatch.setattr(
            pre_handoff_guard,
            "parse_files_likely_touched",
            lambda *_args, **_kwargs: set(),
        )
        monkeypatch.setattr(
            pre_handoff_guard,
            "check_forbidden_surfaces",
            lambda **_kwargs: [],
        )

        def raise_import_error():
            raise RuntimeError("boom")

        monkeypatch.setattr(pre_handoff_guard, "_import_scope_gate", raise_import_error)

        result = pre_handoff_guard.run_guard(
            project_root, self.TICKET, motor_root=motor_root
        )

        assert result["valid"] is False
        assert "Barrera fail-closed" in result["cross_root_guard_error"]

    def test_cross_root_contamination_exception_is_fail_closed(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: ``check_cross_root_contamination`` raises in barrier 6.

        During: patch only the production scope-gate contamination check and
        invoke the guard with distinct repository roots.
        After: the guard is invalid and records the fail-closed diagnostic.
        """
        pre_handoff_guard = self._import_guard()
        project_root, motor_root = self._repos(tmp_path)
        scope_gate = pre_handoff_guard._import_scope_gate()

        def raise_contamination(**_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            scope_gate, "check_cross_root_contamination", raise_contamination
        )

        result = pre_handoff_guard.run_guard(
            project_root, self.TICKET, motor_root=motor_root
        )

        assert result["valid"] is False
        assert "Barrera fail-closed" in result["cross_root_guard_error"]

    def test_cross_root_guard_healthy_path_remains_valid(self, tmp_path: Path) -> None:
        """Before: the non-authority repo has no productive contamination.

        During: run the unpatched production guard.
        After: the handoff remains valid with an empty contamination report.
        """
        pre_handoff_guard = self._import_guard()
        project_root, motor_root = self._repos(tmp_path)

        result = pre_handoff_guard.run_guard(
            project_root, self.TICKET, motor_root=motor_root
        )

        assert result["valid"] is True
        assert result["cross_root_contamination"] == []
        assert "cross_root_guard_error" not in result

    def test_cross_root_guard_reports_real_contamination(self, tmp_path: Path) -> None:
        """Before: the motor contains an untracked productive file.

        During: run the production cross-root scan without injecting errors.
        After: contamination blocks handoff without using the error key.
        """
        pre_handoff_guard = self._import_guard()
        project_root, motor_root = self._repos(tmp_path)
        (motor_root / "foreign_productive.py").write_text(
            "value = 1\n", encoding="utf-8"
        )

        result = pre_handoff_guard.run_guard(
            project_root, self.TICKET, motor_root=motor_root
        )

        assert result["valid"] is False
        assert any(
            "foreign_productive.py" in entry
            for entry in result["cross_root_contamination"]
        )
        assert "cross_root_guard_error" not in result

    def test_redundant_import_error_except_pattern_is_removed(self) -> None:
        """Before: the old redundant exception tuple is present in source.

        During: inspect the production guard text.
        After: the fail-open pattern is absent.
        """
        source = (SCRIPT_PATH.parent / "pre_handoff_guard.py").read_text(
            encoding="utf-8"
        )

        assert "except (ImportError, Exception):" not in source


class TestCanonicalSuiteGreenGate:
    """WOT-2026-010c: handoff requires a fresh green run_pytest_safe.

    The gate reads <motor>/.agent/runtime/pytest-safe/last-run.json and requires
    status==finished + exit_code==0 + tested_commit_sha==HEAD(motor). Fail-closed.
    deliverable_type doc/research/analysis -> auditable skip, not a block.
    """

    @staticmethod
    def _write_last_run(motor: Path, payload: dict) -> Path:
        d = motor / ".agent" / "runtime" / "pytest-safe"
        d.mkdir(parents=True, exist_ok=True)
        p = d / "last-run.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    @staticmethod
    def _head_sha(repo: Path) -> str:
        r = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        return r.stdout.strip()

    def _import_guard(self):
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    def test_missing_last_run_blocks(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert diag.get("canonical_suite_required") is True
        assert "last_run_json" in diag
        assert "remediation" in diag

    def test_corrupt_json_blocks(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        d = motor / ".agent" / "runtime" / "pytest-safe"
        d.mkdir(parents=True, exist_ok=True)
        (d / "last-run.json").write_text("{not valid json", encoding="utf-8")
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert diag.get("canonical_suite_error")

    def test_status_not_finished_blocks(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        self._write_last_run(
            motor,
            {
                "status": "started",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert "finished" in diag.get("reason", "").lower()

    def test_exit_code_nonzero_blocks(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 1,
                "tested_commit_sha": self._head_sha(motor),
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert (
            "exit_code" in diag.get("reason", "").lower()
            or "failed" in diag.get("reason", "").lower()
        )

    def test_stale_sha_blocks(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        # last-run against a different (old) sha, then a new commit moves HEAD
        self._write_last_run(
            motor,
            {"status": "finished", "exit_code": 0, "tested_commit_sha": "deadbeef" * 5},
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert (
            "stale" in diag.get("reason", "").lower()
            or "sha" in diag.get("reason", "").lower()
        )

    def test_fresh_green_passes(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
                "level": "all",
                "args_mode": "default_discovery",
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is True, f"fresh green run must pass: {diag}"

    def test_focal_level_unit_blocks(self, tmp_path: Path) -> None:
        """WOT-2026-010q: level='unit' must block handoff even if fresh+green."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
                "level": "unit",
                "args_mode": "default_discovery",
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert "not_full_suite" in diag.get("reason", "")
        assert "python scripts/run_pytest_safe.py --level all" in diag.get(
            "canonical_suite_error", ""
        )

    def test_explicit_args_blocks(self, tmp_path: Path) -> None:
        """WOT-2026-010q: level='all' + args_mode='explicit_args' must block handoff."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
                "level": "all",
                "args_mode": "explicit_args",
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert "not_full_suite" in diag.get("reason", "")
        assert "python scripts/run_pytest_safe.py --level all" in diag.get(
            "canonical_suite_error", ""
        )

    def test_canonical_suite_passes_all_fields(self, tmp_path: Path) -> None:
        """WOT-2026-010q: level='all' + args_mode='default_discovery' allows handoff."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
                "level": "all",
                "args_mode": "default_discovery",
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is True, f"canonical suite must pass: {diag}"
        assert diag.get("level") == "all"
        assert diag.get("args_mode") == "default_discovery"

    def test_focal_selector_run_does_not_satisfy_handoff(self, tmp_path: Path) -> None:
        """WOT-2026-010l no-regression: a focal --select-from-diff run records
        args_mode=explicit_args (subset appended as explicit pytest args), so the
        010q gate must still block it for --mark-ready. The focal selector is
        ergonomia local only; it must never weaken the canonical handoff."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
                "level": "all",
                # A focal run appends explicit test paths -> explicit_args.
                "args_mode": "explicit_args",
                "focal_selection": {"requested": True, "fell_open": False},
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert "not_full_suite" in diag.get("reason", "")

    def test_audit_window_invalidated_blocks_inherited_branch(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-073e (Pieza c): audit_window_invalidated blocks in the
        inherited-failures branch. The canonical_suite_error must cite the
        CONCRETE value of the field, not a generic message.

        The payload must REACH the inherited branch: exit_code != 0 with a
        non-empty failed_test_ids that is a subset of a level=all
        baseline. A green payload (exit_code 0) would take the fresh_green
        branch instead and leave this branch's check untested.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        concrete_msg = "status --porcelain cambio (2 -> 3 entrada(s))"
        node_id = "tests/foo/test_bar.py::TestFoo::test_one"
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 1,
                "tested_commit_sha": self._head_sha(motor),
                "level": "all",
                "args_mode": "default_discovery",
                "failed_test_ids": [node_id],
                "baseline_failed_test_ids": [node_id],
                "audit_window_invalidated": concrete_msg,
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert diag.get("reason") == "audit_window_invalidated"
        assert concrete_msg in diag.get("canonical_suite_error", ""), (
            f"canonical_suite_error must cite the concrete value: "
            f"{diag.get('canonical_suite_error')}"
        )

    def test_audit_window_check_error_blocks_fresh_green_branch(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-073e (Pieza c): audit_window_check_error blocks in the
        fresh_green branch. The canonical_suite_error must cite the CONCRETE
        value of the field.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        concrete_msg = "git timeout after 30s"
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
                "level": "all",
                "args_mode": "default_discovery",
                "audit_window_check_error": concrete_msg,
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert diag.get("reason") == "audit_window_check_error"
        assert concrete_msg in diag.get("canonical_suite_error", ""), (
            f"canonical_suite_error must cite the concrete value: "
            f"{diag.get('canonical_suite_error')}"
        )

    def test_audit_window_invalidated_blocks_fresh_green_branch(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-073e (Pieza c): the incident's exact shape -- a green seal
        (exit_code 0) that also carries audit_window_invalidated -- must not
        be accredited by the fresh_green branch.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        concrete_msg = "status --porcelain cambio (0 -> 1 entrada(s))"
        self._write_last_run(
            motor,
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": self._head_sha(motor),
                "level": "all",
                "args_mode": "default_discovery",
                "audit_window_invalidated": concrete_msg,
            },
        )
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert diag.get("reason") == "audit_window_invalidated"
        assert concrete_msg in diag.get("canonical_suite_error", ""), (
            f"canonical_suite_error must cite the concrete value: "
            f"{diag.get('canonical_suite_error')}"
        )


# =============================================================================
# Tests for WOT-2026-010d: Pause/Resume functionality in pre_handoff_guard
# =============================================================================


class TestPreHandoffGuardWithPause(TestPreHandoffGuard):
    """Tests for detecting active pauses during handoff (WOT-2026-010d integration)."""

    def test_handoff_guard_detects_active_pause(self, tmp_path: Path) -> None:
        """pre_handoff_guard must detect an active pause and block handoff."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create active pause artifact
        collab_dir = repo / ".agent" / "collaboration" / "paused"
        collab_dir.mkdir(parents=True, exist_ok=True)
        pause_artifact = collab_dir / "WOT-2026-010d.json"
        pause_artifact.write_text(
            json.dumps(
                {
                    "ticket_id": "WOT-2026-010d",
                    "status": "PAUSED",
                    "reason": "Pausing for hotfix",
                    "timestamp": "2026-06-16T12:00:00+00:00",
                },
                indent=2,
            )
        )

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WOT-2026-010d",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        # Handoff must be blocked
        assert result.returncode != 0, "Handoff guard must block with active pause"
        output = json.loads(result.stdout)
        assert output.get("valid") is False

    def test_handoff_guard_detects_corrupted_pause(self, tmp_path: Path) -> None:
        """pre_handoff_guard must detect and report corrupted pause artifacts."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create corrupted pause artifact
        collab_dir = repo / ".agent" / "collaboration" / "paused"
        collab_dir.mkdir(parents=True, exist_ok=True)
        pause_artifact = collab_dir / "WOT-2026-010d.json"
        pause_artifact.write_text("{invalid json without closing")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WOT-2026-010d",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        # Handoff must be blocked due to corrupted artifact
        assert result.returncode != 0
        output = json.loads(result.stdout) if result.stdout else {}
        assert output.get("valid") is False or "paused" in result.stderr.lower()

    def test_handoff_succeeds_without_pause(self, tmp_path: Path) -> None:
        """Handoff proceeds normally when no pause is present."""
        repo = tmp_path / "repo"
        init_git_repo(repo)

        # Create minimal work_plan.md
        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        work_plan = collab_dir / "work_plan.md"
        work_plan.write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n"
        )

        subprocess.run(
            ["git", "add", ".agent"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add .agent directory"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create M3 checkpoint
        write_green_last_run(repo, ticket_id="WOT-2026-010d")
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-010d")

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WOT-2026-010d",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

        # Should pass (no pause blocking)
        assert result.returncode == 0
        output = json.loads(result.stdout)
        assert output.get("valid") is True


class TestRunnerWritesTestedSha:
    """WOT-2026-010c: run_pytest_safe records tested_commit_sha for the gate."""

    def test_delivery_head_sha_matches_git(self) -> None:
        """_delivery_head_sha returns the delivery repo HEAD.

        In this motor-test context (no AGENT_PROJECT_ROOT, delivery_authority
        defaults to repo_motor), the delivery repo is the motor, so it returns
        the motor HEAD.
        """
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import run_pytest_safe

        motor_root = SCRIPT_PATH.parent.parent
        expected = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=motor_root,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert run_pytest_safe._delivery_head_sha() == expected

    def test_gate_blocks_when_sha_differs_from_head(self, tmp_path: Path) -> None:
        """If tested_commit_sha != HEAD, the gate blocks even with exit_code 0."""
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        motor = tmp_path / "motor"
        init_git_repo(motor)
        d = motor / ".agent" / "runtime" / "pytest-safe"
        d.mkdir(parents=True, exist_ok=True)
        # Green run but against an old/foreign sha.
        (d / "last-run.json").write_text(
            json.dumps(
                {
                    "status": "finished",
                    "exit_code": 0,
                    "tested_commit_sha": "0" * 40,
                }
            ),
            encoding="utf-8",
        )
        ok, diag = pre_handoff_guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert "stale" in diag.get("reason", "").lower()


class TestCanonicalSuiteDiagPropagation:
    """WOT-2026-010c review fix: the structured diag must reach the CLI/JSON.

    The controller's _fail_closeout propagates guard_result["canonical_suite"],
    so the script must emit it in --json output when the suite is not fresh-green.
    """

    def test_cli_json_includes_canonical_suite_diag(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        init_git_repo(repo)
        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# Work Plan\n- **deliverable_type:** code\n", encoding="utf-8"
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "wp"], cwd=repo, check=True, capture_output=True
        )
        create_checkpoint_tag(repo, "checkpoint/review-WOT-2026-TEST")
        # Red suite (exit_code 1) fresh against HEAD.
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
        ).stdout.strip()
        d = repo / ".agent" / "runtime" / "pytest-safe"
        d.mkdir(parents=True, exist_ok=True)
        (d / "last-run.json").write_text(
            json.dumps(
                {"status": "finished", "exit_code": 1, "tested_commit_sha": head}
            ),
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                "WOT-2026-TEST",
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )
        output = json.loads(result.stdout)
        assert output["valid"] is False
        cs = output.get("canonical_suite")
        assert cs is not None, "canonical_suite must be present in CLI JSON"
        assert cs.get("canonical_suite_required") is True
        # The structured self-service fields must all be present.
        for field in (
            "reason",
            "remediation",
            "last_run_json",
            "canonical_suite_error",
        ):
            assert field in cs, f"missing {field} in canonical_suite diag"


# =============================================================================
# WOT-2026-010i: Forbidden Surfaces handoff barrier
# =============================================================================


class TestForbiddenSurfacesBarrier:
    """A diff touching a declared Forbidden Surface must block handoff."""

    def _import_guard(self):
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    @staticmethod
    def _write_work_plan(repo: Path, forbidden_lines: str) -> None:
        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# Work Plan\n\n"
            "## Files Likely Touched\n\n"
            "- `scripts/foo.py`\n\n"
            "## Forbidden Surfaces\n\n"
            f"{forbidden_lines}\n",
            encoding="utf-8",
        )

    def test_changed_file_in_forbidden_blocks(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._write_work_plan(repo, "- `scripts/run_pytest_safe.py`\n")

        changed = {str((repo / "scripts" / "run_pytest_safe.py").resolve())}
        hits = guard.check_forbidden_surfaces(
            changed_files=changed, project_root=repo, motor_root=None
        )
        assert hits, "a changed file in Forbidden Surfaces must be reported"
        assert "run_pytest_safe.py" in hits[0]

    def test_changed_file_not_forbidden_passes(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._write_work_plan(repo, "- `scripts/run_pytest_safe.py`\n")

        changed = {str((repo / "scripts" / "foo.py").resolve())}
        hits = guard.check_forbidden_surfaces(
            changed_files=changed, project_root=repo, motor_root=None
        )
        assert hits == [], "a non-forbidden changed file must not be flagged"

    def test_conceptual_forbidden_entry_not_a_false_path(self, tmp_path: Path) -> None:
        """Conceptual entries like 'cache pytest' are not concrete paths and
        must not produce spurious matches (no false positive from prose)."""
        guard = self._import_guard()
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._write_work_plan(repo, "- cache pytest\n- xdist/sharding\n")

        changed = {str((repo / "scripts" / "foo.py").resolve())}
        hits = guard.check_forbidden_surfaces(
            changed_files=changed, project_root=repo, motor_root=None
        )
        assert hits == []


# =============================================================================
# WOT-2026-010i: commit-visible barrier for code/mixed
# =============================================================================


class TestCommitVisibleBarrier:
    """code/mixed packets must carry a repo_motor commit naming the ticket."""

    def _import_guard(self):
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    @staticmethod
    def _commit(repo: Path, message: str) -> None:
        (repo / f"f_{abs(hash(message)) % 10000}.txt").write_text(message)
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", message],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    def test_code_without_visible_commit_blocks(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        repo = tmp_path / "motor"
        init_git_repo(repo)
        self._commit(repo, "unrelated change without ticket")

        ok, diag = guard.assert_ticket_commit_visible(
            ticket_id="WOT-2026-010i",
            deliverable_type="code",
            motor_root=repo,
        )
        assert ok is False
        assert diag.get("reason") == "no_visible_commit"
        assert "WOT-2026-010i" in diag.get("remediation", "")

    def test_mixed_with_visible_commit_passes(self, tmp_path: Path) -> None:
        guard = self._import_guard()
        repo = tmp_path / "motor"
        init_git_repo(repo)
        self._commit(repo, "WOT-2026-010i: harden handoff barriers")

        ok, diag = guard.assert_ticket_commit_visible(
            ticket_id="WOT-2026-010i",
            deliverable_type="mixed",
            motor_root=repo,
        )
        assert ok is True
        assert diag.get("reason") == "commit_visible"

    def test_analysis_exempt_without_commit(self, tmp_path: Path) -> None:
        """Documentation/analysis tickets do not require a code commit."""
        guard = self._import_guard()
        repo = tmp_path / "motor"
        init_git_repo(repo)
        self._commit(repo, "unrelated change without ticket")

        ok, diag = guard.assert_ticket_commit_visible(
            ticket_id="WOT-2026-010i",
            deliverable_type="analysis",
            motor_root=repo,
        )
        assert ok is True
        assert diag.get("reason") == "deliverable_type_exempt"

    def test_git_failure_fails_closed_for_code(self, tmp_path: Path) -> None:
        """A git failure for a code ticket must block (fail-closed), not pass."""
        guard = self._import_guard()

        def _boom(*_a, **_k):
            raise FileNotFoundError("git not found")

        ok, diag = guard.assert_ticket_commit_visible(
            ticket_id="WOT-2026-010i",
            deliverable_type="code",
            motor_root=tmp_path,
            run_fn=_boom,
        )
        assert ok is False
        assert diag.get("reason") == "git_log_failed"


# =============================================================================
# WOT-2026-017a: PRE_EXISTING_SUITE_RED - subset-of-baseline barrier tests
# =============================================================================


class TestPreExistingSuiteRed:
    """T1-T5 barrier tests for WOT-2026-017a (PRE_EXISTING_SUITE_RED).

    The guard must distinguish pre-existing (inherited) failures from new
    regressions using failed_test_ids and baseline_failed_test_ids in
    last-run.json.
    """

    @staticmethod
    def _write_last_run(motor: Path, payload: dict) -> None:
        d = motor / ".agent" / "runtime" / "pytest-safe"
        d.mkdir(parents=True, exist_ok=True)
        (d / "last-run.json").write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def _head_sha(repo: Path) -> str:
        r = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        return r.stdout.strip()

    def _import_guard(self):
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    def _base_payload(self, repo: Path, exit_code: int) -> dict:
        """Return a minimal valid last-run payload for the given repo and exit_code."""
        return {
            "status": "finished",
            "exit_code": exit_code,
            "tested_commit_sha": self._head_sha(repo),
            "baseline_commit": self._head_sha(repo),
            "level": "all",
            "args_mode": "default_discovery",
        }

    # ------------------------------------------------------------------
    # T1: inherited failure -> handoff PERMITTED
    # ------------------------------------------------------------------

    def test_t1_inherited_failure_permits_handoff(self, tmp_path: Path) -> None:
        """T1: suite with a pre-existing failure that matches the baseline -> PERMITTED.

        exit_code=1, failed_test_ids=[X], baseline_failed_test_ids=[X].
        A.issubset(B) -> reason=inherited_failures_subset.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-017a")

        node_id = "tests/foo/test_bar.py::TestFoo::test_one"
        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = [node_id]
        payload["baseline_failed_test_ids"] = [node_id]
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is True, f"inherited failures must permit handoff: {diag}"
        assert diag.get("reason") == "inherited_failures_subset", diag
        assert node_id in diag.get("inherited_test_ids", []), diag
        assert "baseline_run_sha" in diag, diag

    def test_f06_nonempty_inherited_subset_permits_handoff(
        self, tmp_path: Path
    ) -> None:
        """f-06: real non-empty node-id subset keeps carry-forward green.

        Both lists contain real pytest node-id strings, the current failures
        are a proper subset of the baseline, and the canonical-run guards are
        explicitly satisfied: fresh SHA, valid audit window, and pytest runner.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)

        inherited_id = "tests/foo/test_bar.py::TestFoo::test_one"
        other_baseline_id = "tests/foo/test_bar.py::TestFoo::test_two"
        payload = self._base_payload(motor, exit_code=1)
        payload.update(
            {
                "failed_test_ids": [inherited_id],
                "baseline_failed_test_ids": [inherited_id, other_baseline_id],
                "audit_window_invalidated": "",
                "audit_window_check_error": "",
                "runner": "pytest",
            }
        )
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is True, f"inherited failures must permit handoff: {diag}"
        assert diag["reason"] == "inherited_failures_subset"

    # ------------------------------------------------------------------
    # T2: new failure -> handoff BLOCKED
    # ------------------------------------------------------------------

    def test_t2_new_failure_blocks_handoff(self, tmp_path: Path) -> None:
        """T2: suite with a new failure not in the baseline -> BLOCKED.

        exit_code=1, failed_test_ids=[test_nuevo], baseline_failed_test_ids=[].
        A - B != {} -> reason=regression_new_failures.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-017a")

        new_id = "tests/new_test.py::test_nuevo"
        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = [new_id]
        payload["baseline_failed_test_ids"] = []  # no pre-existing failures
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False, f"new failure must block handoff: {diag}"
        assert diag.get("reason") == "regression_new_failures", diag
        assert new_id in diag.get("new_failures", []), diag

    def test_t9_incoherent_baseline_commit_blocks_handoff(self, tmp_path: Path) -> None:
        """An inherited payload with a different baseline anchor is blocked."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        head = self._head_sha(motor)
        node_id = "tests/foo/test_bar.py::test_inherited"
        payload = self._base_payload(motor, exit_code=1)
        payload.update(
            {
                "failed_test_ids": [node_id],
                "baseline_failed_test_ids": [node_id],
                "baseline_commit": "0" * 40,
            }
        )
        self._write_last_run(motor, payload)
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert diag["reason"] == "baseline_commit_incoherent"
        assert head in diag["canonical_suite_error"]

    def test_t10_missing_baseline_commit_blocks_handoff(self, tmp_path: Path) -> None:
        """An inherited payload without a baseline anchor is blocked."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        node_id = "tests/foo/test_bar.py::test_inherited"
        payload = self._base_payload(motor, exit_code=1)
        payload.pop("baseline_commit")
        payload.update(
            {"failed_test_ids": [node_id], "baseline_failed_test_ids": [node_id]}
        )
        self._write_last_run(motor, payload)
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is False
        assert diag["reason"] == "baseline_commit_incoherent"

    def test_t11_declared_baseline_allows_inherited_handoff(
        self, tmp_path: Path
    ) -> None:
        """An explicitly declared baseline remains an accepted inherited run."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        node_id = "tests/foo/test_bar.py::test_inherited"
        payload = self._base_payload(motor, exit_code=1)
        payload.update(
            {
                "failed_test_ids": [node_id],
                "baseline_failed_test_ids": [node_id],
                "baseline_declared": True,
            }
        )
        self._write_last_run(motor, payload)
        ok, diag = guard.assert_canonical_suite_green(motor, "code")
        assert ok is True
        assert diag["reason"] == "inherited_failures_subset"

    # ------------------------------------------------------------------
    # T3: fail-closed sub-cases
    # ------------------------------------------------------------------

    def test_t3a_last_run_missing_blocks(self, tmp_path: Path) -> None:
        """T3a: last-run.json absent -> BLOCKED (reason=last_run_missing)."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False
        assert diag.get("reason") == "last_run_missing"

    def test_t3b_unparseable_json_blocks(self, tmp_path: Path) -> None:
        """T3b: last-run.json with invalid JSON -> BLOCKED (reason=last_run_unparseable)."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        d = motor / ".agent" / "runtime" / "pytest-safe"
        d.mkdir(parents=True, exist_ok=True)
        (d / "last-run.json").write_text("{not valid json", encoding="utf-8")

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False
        assert "unparseable" in diag.get("reason", "").lower()

    def test_t3c_failed_test_ids_absent_with_nonzero_blocks(
        self, tmp_path: Path
    ) -> None:
        """T3c: exit_code!=0 but failed_test_ids absent -> BLOCKED (fail-closed).

        WOT-2026-017b (reopen): the old D5c-only reason
        "failed_test_ids_missing_with_nonzero_exit" was subsumed into a single
        discriminant that also catches the present-but-empty shape (see T6a/T6b).
        The reason string changed to "nonzero_exit_but_no_failed_ids
        (state-leak suspected)" but the blocking behavior for the absent-field
        case (this test's intent) is unchanged: it still blocks.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        payload = self._base_payload(motor, exit_code=1)
        # Deliberately omit failed_test_ids to simulate an old-runner last-run.
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False
        assert (
            diag.get("reason")
            == "nonzero_exit_but_no_failed_ids (state-leak suspected)"
        ), diag

    def test_t3d_wrong_level_blocks(self, tmp_path: Path) -> None:
        """T3d: level != 'all' with exit_code != 0 -> BLOCKED (not_full_suite).

        D7: the baseline is only valid when produced with level=all +
        default_discovery; a focal run must not satisfy the inheritance gate.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        payload = self._base_payload(motor, exit_code=1)
        payload["level"] = "unit"  # wrong level
        payload["failed_test_ids"] = ["tests/foo/test_bar.py::test_x"]
        payload["baseline_failed_test_ids"] = ["tests/foo/test_bar.py::test_x"]
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False
        assert "not_full_suite" in diag.get("reason", ""), diag

    # ------------------------------------------------------------------
    # T4: MUTATION - same count, different test-id -> BLOCKED
    # ------------------------------------------------------------------

    def test_t4_mutation_same_count_different_id_blocks(self, tmp_path: Path) -> None:
        """T4: test A goes red->green and test B goes green->red simultaneously.

        Baseline has [test_A] failing; current run has [test_B] failing.
        Conteo = 1 in both cases, but B is not in baseline -> BLOCKED.
        Proves the comparison is by node-id identity, not count.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-017a")

        test_a = "tests/foo/test_bar.py::TestFoo::test_a"
        test_b = "tests/foo/test_bar.py::TestFoo::test_b"

        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = [test_b]  # B is now failing
        payload["baseline_failed_test_ids"] = [test_a]  # A was failing before
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False, f"Mutation (same count, different id) must block: {diag}"
        assert diag.get("reason") == "regression_new_failures", diag
        assert test_b in diag.get("new_failures", []), diag

    # ------------------------------------------------------------------
    # T5: guard regression test (mutation-verify)
    # ------------------------------------------------------------------

    def test_t5_guard_regression_binary_block_vs_subset(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """T5: verifies that the fix changed behavior in the correct direction.

        Phase 1 (pre-fix simulation): monkeypatch assert_canonical_suite_green
        to restore the binary block (if exit_code != 0: return False). Confirm
        that with inherited failures (T1 scenario) the OLD behavior BLOCKS -
        i.e. the bug is present without the fix.

        Phase 2 (post-fix): use the real guard. Confirm that the same T1
        scenario PERMITS, and that a T2 scenario (new failure) BLOCKS.
        """
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-017a")

        inherited_id = "tests/foo/test_bar.py::TestFoo::test_one"
        new_id = "tests/foo/test_bar.py::TestFoo::test_two"

        def _make_payload(exit_code: int, failed: list, baseline: list) -> dict:
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=motor,
                capture_output=True,
                text=True,
            ).stdout.strip()
            return {
                "status": "finished",
                "exit_code": exit_code,
                "tested_commit_sha": head,
                "baseline_commit": head,
                "level": "all",
                "args_mode": "default_discovery",
                "failed_test_ids": failed,
                "baseline_failed_test_ids": baseline,
            }

        def _write(payload: dict) -> None:
            d = motor / ".agent" / "runtime" / "pytest-safe"
            d.mkdir(parents=True, exist_ok=True)
            (d / "last-run.json").write_text(json.dumps(payload), encoding="utf-8")

        # --- Phase 1: simulate the OLD binary block -----------------------
        # Monkeypatch assert_canonical_suite_green with the pre-fix behavior.
        _original_fn = pre_handoff_guard.assert_canonical_suite_green

        def _binary_block(motor_root, deliverable_type):
            """Pre-fix implementation: exit_code != 0 always blocks."""
            import json as _json

            last_run = (
                motor_root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
            )
            if not last_run.exists():
                return False, {"reason": "last_run_missing"}
            try:
                data = _json.loads(last_run.read_text(encoding="utf-8"))
            except Exception:
                return False, {"reason": "last_run_unparseable"}
            if data.get("status") != "finished":
                return False, {"reason": "status_not_finished"}
            # THE BUG: binary block without subset comparison
            if data.get("exit_code") != 0:
                return False, {
                    "reason": "exit_code_nonzero (binary block)",
                    "canonical_suite_error": "pre-fix behavior",
                }
            return True, {"reason": "fresh_green"}

        monkeypatch.setattr(
            pre_handoff_guard, "assert_canonical_suite_green", _binary_block
        )

        # T1 scenario with the pre-fix (binary) guard -> must BLOCK (bug lives)
        _write(_make_payload(1, [inherited_id], [inherited_id]))
        ok_pre, diag_pre = pre_handoff_guard.assert_canonical_suite_green(motor, "code")
        assert ok_pre is False, (
            "T5 pre-fix: binary block must reject inherited failures "
            f"(the bug must be present without the fix): {diag_pre}"
        )

        # --- Phase 2: restore the real (post-fix) guard -------------------
        monkeypatch.setattr(
            pre_handoff_guard, "assert_canonical_suite_green", _original_fn
        )

        # T1 scenario with the fix -> must PERMIT
        _write(_make_payload(1, [inherited_id], [inherited_id]))
        ok_t1, diag_t1 = pre_handoff_guard.assert_canonical_suite_green(motor, "code")
        assert ok_t1 is True, (
            f"T5 post-fix: inherited failures must permit handoff: {diag_t1}"
        )
        assert diag_t1.get("reason") == "inherited_failures_subset", diag_t1

        # T2 scenario with the fix -> must BLOCK
        _write(_make_payload(1, [new_id], []))
        ok_t2, diag_t2 = pre_handoff_guard.assert_canonical_suite_green(motor, "code")
        assert ok_t2 is False, f"T5 post-fix: new failure must block handoff: {diag_t2}"
        assert diag_t2.get("reason") == "regression_new_failures", diag_t2

        # T4 scenario with the fix (mutation) -> must BLOCK
        _write(_make_payload(1, [new_id], [inherited_id]))
        ok_t4, diag_t4 = pre_handoff_guard.assert_canonical_suite_green(motor, "code")
        assert ok_t4 is False, (
            f"T5 post-fix: mutation (same count, different id) must block: {diag_t4}"
        )
        assert diag_t4.get("reason") == "regression_new_failures", diag_t4

    # ------------------------------------------------------------------
    # T6: WOT-2026-017b (reopen) - state-leak false-green adversarial tests
    # ------------------------------------------------------------------

    def test_t6a_present_empty_failed_ids_blocks_state_leak(
        self, tmp_path: Path
    ) -> None:
        """T6a: exit_code!=0, failed_test_ids=[] (present but empty) -> BLOCKED.

        This is the false-green bug found on review of WOT-2026-017a: pytest
        crashed/was killed in a way that forced a nonzero exit_code without
        enumerating any individual FAILED test (collection crash, OOM/SIGKILL,
        or another state-leak). Before the fix, a_set=set() is always a
        subset of any baseline -> new_failures={} -> the old code returned
        (True, reason=inherited_failures_subset), permitting a handoff over an
        opaque, unenumerated failure. The fix must block this regardless of
        what the baseline contains (tested with an empty baseline AND a
        non-empty baseline to prove the block does not depend on B).
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-017a")

        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = []  # present, but empty: no ids enumerated
        payload["baseline_failed_test_ids"] = [
            "tests/foo/test_bar.py::TestFoo::test_one"
        ]
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False, (
            f"state-leak (present-but-empty failed_test_ids) must block, "
            f"not be treated as an inherited-failures subset: {diag}"
        )
        assert (
            diag.get("reason")
            == "nonzero_exit_but_no_failed_ids (state-leak suspected)"
        ), diag

        # Also confirm the block does not depend on the baseline being non-empty:
        # an empty baseline is the worst case for the OLD bug (set() - set() = {}
        # either way), so re-check with baseline_failed_test_ids=[] too.
        payload["baseline_failed_test_ids"] = []
        self._write_last_run(motor, payload)
        ok2, diag2 = guard.assert_canonical_suite_green(motor, "code")
        assert ok2 is False, f"state-leak must block with empty baseline too: {diag2}"
        assert (
            diag2.get("reason")
            == "nonzero_exit_but_no_failed_ids (state-leak suspected)"
        ), diag2

    def test_t6c_incomplete_junit_enumeration_keeps_fail_closed_behavior(
        self, tmp_path: Path
    ) -> None:
        """An incomplete XML enumeration remains blocked like an empty one."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-017c")

        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = []
        payload["error_test_ids"] = []
        payload["failure_details"] = {}
        payload["enumeration_status"] = "incomplete"
        payload["baseline_failed_test_ids"] = [
            "tests/foo/test_bar.py::TestFoo::test_one"
        ]
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False
        assert (
            diag.get("reason")
            == "nonzero_exit_but_no_failed_ids (state-leak suspected)"
        ), diag

    def test_t6b_absent_failed_ids_still_blocks_after_refactor(
        self, tmp_path: Path
    ) -> None:
        """T6b: failed_test_ids absent (the original D5c case) still blocks.

        Confirms the refactor that subsumed D5c into the single
        nonzero_exit_but_no_failed_ids discriminant did not regress the
        field-absent case (old-runner last-run.json without the field at all).
        Same scenario as test_t3c_failed_test_ids_absent_with_nonzero_blocks;
        kept here too as an explicit T6 pair so the adversarial intent (absent
        vs present-empty are the same failure mode) is visible side by side.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-017a")

        payload = self._base_payload(motor, exit_code=1)
        # failed_test_ids deliberately not set at all (field absent).
        assert "failed_test_ids" not in payload
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False, f"absent failed_test_ids must still block: {diag}"
        assert (
            diag.get("reason")
            == "nonzero_exit_but_no_failed_ids (state-leak suspected)"
        ), diag


# =============================================================================
# WOT-2026-069w: a parallel run with leaks is not evidence
# =============================================================================


_LEAK_NODE_ID = "tests/foo/test_bar.py::TestFoo::test_one"
_LEAK = {"report": "state-gw0.json", "nodeid": _LEAK_NODE_ID, "kind": "env"}
_XDIST_PARALLEL = {"requested": True, "enabled": True, "workers": 8, "dist": "loadfile"}
# WOT-2026-370r: what the run itself saw, next to what the seal says.
_PARALLEL_RESULT = {
    "passed": 8,
    "parallel_result": {
        "exit_code": 0,
        "passed": 8,
        "workers": {f"gw{number}": 1 for number in range(8)},
    },
}
_XDIST_SERIAL = {
    "requested": False,
    "enabled": False,
    "workers": None,
    "dist": "serial",
}


class TestParallelLeaksRejected:
    """A leaked parallel run is neither green nor an inherited red."""

    def _run(self, tmp_path: Path, *, exit_code: int, **fields) -> tuple[bool, dict]:
        """Write one last-run.json in a fresh repo and return the verdict."""
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        motor = tmp_path / "motor"
        init_git_repo(motor)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=motor,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        failed = [_LEAK_NODE_ID] if exit_code else []
        payload = {
            "status": "finished",
            "exit_code": exit_code,
            "tested_commit_sha": head,
            "baseline_commit": head,
            "level": "all",
            "args_mode": "default_discovery",
            "runner": "pytest",
            "failed_test_ids": failed,
            "baseline_failed_test_ids": failed,
            **fields,
        }
        target = motor / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(payload), encoding="utf-8")
        return pre_handoff_guard.assert_canonical_suite_green(motor, "code")

    @pytest.mark.parametrize("exit_code", [0, 1])
    def test_leaks_block_both_accepting_branches(
        self, tmp_path: Path, exit_code: int
    ) -> None:
        """i-01/i-02: with leaks, neither the green nor the inherited red pass."""
        case_id = "i-01" if exit_code else "i-02"
        ok, diag = self._run(
            tmp_path,
            exit_code=exit_code,
            xdist=_XDIST_PARALLEL,
            leaks=[_LEAK],
            parallel_evidence_dir="evidencia-069w",
        )

        assert ok is False, f"{case_id}: {diag}"
        assert diag["reason"] == "parallel_leaks", f"{case_id}: {diag}"
        assert "1 leak(s)" in diag["canonical_suite_error"], f"{case_id}: {diag}"
        assert diag["parallel_evidence_dir"] == "evidencia-069w", f"{case_id}: {diag}"
        assert "without --xdist-workers" in diag["remediation"], f"{case_id}: {diag}"

    def test_leaks_without_failed_ids_name_the_leak(self, tmp_path: Path) -> None:
        """i-02: a run red only because of its leaks says so."""
        ok, diag = self._run(
            tmp_path,
            exit_code=1,
            xdist=_XDIST_PARALLEL,
            leaks=[_LEAK],
            failed_test_ids=[],
        )

        assert ok is False, f"i-02: {diag}"
        assert diag["reason"] == "parallel_leaks", f"i-02: {diag}"

    @pytest.mark.parametrize("exit_code", [0, 1])
    @pytest.mark.parametrize(
        "fields", [{}, {"leaks": None}, {"leaks": 0}, {"leaks": {}}]
    )
    def test_parallel_run_without_a_leak_list_blocks(
        self, tmp_path: Path, exit_code: int, fields: dict
    ) -> None:
        """i-03: not knowing whether it leaked is not the same as no leaks."""
        ok, diag = self._run(
            tmp_path, exit_code=exit_code, xdist=_XDIST_PARALLEL, **fields
        )

        assert ok is False, f"i-03: {diag}"
        assert diag["reason"] == "parallel_leaks_unknown", f"i-03: {diag}"

    @pytest.mark.parametrize(
        ("exit_code", "reason"), [(0, "fresh_green"), (1, "inherited_failures_subset")]
    )
    @pytest.mark.parametrize(
        "fields",
        [
            {"xdist": _XDIST_PARALLEL, "leaks": [], **_PARALLEL_RESULT},
            {"xdist": _XDIST_SERIAL},
            {"xdist": None},
            {},
        ],
        ids=["parallel-clean", "serial", "xdist-null", "legacy"],
    )
    def test_runs_without_leaks_keep_their_verdict(
        self, tmp_path: Path, exit_code: int, reason: str, fields: dict
    ) -> None:
        """i-04: clean parallel, serial and older artifacts change nothing."""
        ok, diag = self._run(tmp_path, exit_code=exit_code, **fields)

        assert ok is True, f"i-04: {diag}"
        assert diag["reason"] == reason, f"i-04: {diag}"

    @pytest.mark.parametrize(
        "change", [{"passed": 9}, {"parallel_result": None}], ids=["more", "absent"]
    )
    def test_370r_a_parallel_seal_that_says_more_than_its_run_blocks(
        self, tmp_path: Path, change: dict
    ) -> None:
        """Without leaks, the seal still has to agree with its own evidence."""
        fields = {"xdist": _XDIST_PARALLEL, "leaks": [], **_PARALLEL_RESULT, **change}
        ok, diag = self._run(tmp_path, exit_code=0, **fields)

        assert ok is False, diag
        assert diag["reason"] == "parallel_result_mismatch", diag

    @pytest.mark.parametrize("fields", [{"level": "unit"}, {"args_mode": "explicit"}])
    def test_partial_parallel_run_keeps_its_own_reason(
        self, tmp_path: Path, fields: dict
    ) -> None:
        """i-04: a partial run is still rejected for being partial."""
        ok, diag = self._run(tmp_path, exit_code=1, xdist=_XDIST_PARALLEL, **fields)

        assert ok is False, f"i-04: {diag}"
        assert diag["reason"].startswith("not_full_suite"), f"i-04: {diag}"


# =============================================================================
# WOT-2026-058g: degraded-runner barrier tests
# =============================================================================


class TestDegradedRunnerRejected:
    """WOT-2026-058g: a run produced by the degraded `unittest` fallback is
    NOT a canonical suite run, on EITHER accepting branch.

    run_pytest_safe falls back to `unittest discover` when the resolved
    interpreter has no pytest, and records runner="unittest". Before this
    barrier the gate validated five fields (status, exit_code,
    tested_commit_sha, level, args_mode) and none of them distinguished
    pytest from the degradation, so a suite that may never have run reached
    handoff as fresh_green.

    Both accepting branches are covered because a fix pinned only on
    fresh_green would leave inherited_failures_subset open.
    """

    @staticmethod
    def _write_last_run(motor: Path, payload: dict) -> None:
        d = motor / ".agent" / "runtime" / "pytest-safe"
        d.mkdir(parents=True, exist_ok=True)
        (d / "last-run.json").write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def _head_sha(repo: Path) -> str:
        r = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        return r.stdout.strip()

    def _import_guard(self):
        import sys

        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    def _base_payload(self, repo: Path, exit_code: int) -> dict:
        return {
            "status": "finished",
            "exit_code": exit_code,
            "tested_commit_sha": self._head_sha(repo),
            "baseline_commit": self._head_sha(repo),
            "level": "all",
            "args_mode": "default_discovery",
        }

    # ------------------------------------------------------------------
    # DoD 1a: case B -- degraded runner on the fresh_green branch -> BLOCKED
    # ------------------------------------------------------------------

    def test_degraded_runner_blocks_fresh_green_branch(self, tmp_path: Path) -> None:
        """Case B: runner=unittest, exit_code=0 -> blocked (was fresh_green)."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)

        payload = self._base_payload(motor, exit_code=0)
        payload["runner"] = "unittest"
        payload["passed"] = None
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False, f"degraded runner must block on fresh branch: {diag}"
        assert diag.get("reason") == "degraded_runner", diag
        assert diag.get("runner") == "unittest", diag
        # DoD 5: remediation is actionable and names the re-run command.
        assert "run_pytest_safe.py --level all" in diag.get("remediation", ""), diag

    def test_degraded_runner_blocks_even_when_unittest_passed(
        self, tmp_path: Path
    ) -> None:
        """Case E: unittest with passed=12 still blocks.

        Proves the barrier does not depend on the degraded telemetry being
        empty: the gate never looked at `passed`, so a unittest run that
        APPROVES was equally accepted before the fix.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)

        payload = self._base_payload(motor, exit_code=0)
        payload["runner"] = "unittest"
        payload["passed"] = 12
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False, f"unittest run must block even when passing: {diag}"
        assert diag.get("reason") == "degraded_runner", diag

    # ------------------------------------------------------------------
    # DoD 1b: case F -- degraded runner on the inherited branch -> BLOCKED
    # ------------------------------------------------------------------

    def test_degraded_runner_blocks_inherited_failures_branch(
        self, tmp_path: Path
    ) -> None:
        """Case F: runner=unittest with inherited failures -> blocked.

        The second accepting branch (inherited_failures_subset) reached
        `return True` without ever consulting the runner.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-058g")

        node_id = "tests/foo/test_bar.py::TestFoo::test_one"
        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = [node_id]
        payload["baseline_failed_test_ids"] = [node_id]
        payload["runner"] = "unittest"
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is False, f"degraded runner must block on inherited branch: {diag}"
        assert diag.get("reason") == "degraded_runner", diag

    # ------------------------------------------------------------------
    # DoD 2: positive controls intact, one per branch
    # ------------------------------------------------------------------

    def test_pytest_runner_still_passes_fresh_green(self, tmp_path: Path) -> None:
        """Case A CONTROL+: runner=pytest still reaches fresh_green."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)

        payload = self._base_payload(motor, exit_code=0)
        payload["runner"] = "pytest"
        payload["passed"] = 5712
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is True, f"pytest run must still pass: {diag}"
        assert diag.get("reason") == "fresh_green", diag

    def test_pytest_runner_still_passes_inherited_failures(
        self, tmp_path: Path
    ) -> None:
        """Case F-control: runner=pytest with inherited failures still passes."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-058g")

        node_id = "tests/foo/test_bar.py::TestFoo::test_one"
        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = [node_id]
        payload["baseline_failed_test_ids"] = [node_id]
        payload["runner"] = "pytest"
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is True, f"pytest inherited failures must still pass: {diag}"
        assert diag.get("reason") == "inherited_failures_subset", diag

    # ------------------------------------------------------------------
    # DoD 3: legacy-compat -- an absent `runner` field is ACCEPTED
    # ------------------------------------------------------------------

    def test_absent_runner_field_is_accepted_legacy_compat(
        self, tmp_path: Path
    ) -> None:
        """Case C: last-run.json predating the `runner` field still passes.

        IMPERATIVE, not a preference: rejecting it would propagate the red
        beyond handoff -- preflight_closeout, check_suite_freshness,
        collect_system_health, backlog_reconcile and run_gates_dispatch all
        read this same artifact.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)

        payload = self._base_payload(motor, exit_code=0)
        assert "runner" not in payload
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is True, f"absent runner must be accepted (legacy): {diag}"
        assert diag.get("reason") == "fresh_green", diag

    def test_absent_runner_field_accepted_on_inherited_branch(
        self, tmp_path: Path
    ) -> None:
        """Case C, inherited branch: legacy-compat holds on BOTH branches."""
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, "WOT-2026-058g")

        node_id = "tests/foo/test_bar.py::TestFoo::test_one"
        payload = self._base_payload(motor, exit_code=1)
        payload["failed_test_ids"] = [node_id]
        payload["baseline_failed_test_ids"] = [node_id]
        assert "runner" not in payload
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "code")

        assert ok is True, f"absent runner must be accepted (legacy): {diag}"
        assert diag.get("reason") == "inherited_failures_subset", diag

    # ------------------------------------------------------------------
    # Scope guard: the legitimate non-code skip (:579) is NOT touched
    # ------------------------------------------------------------------

    def test_documentation_skip_unaffected_by_degraded_runner(
        self, tmp_path: Path
    ) -> None:
        """Case G: deliverable_type=documentation still skips, runner aside.

        The deliverable_type_skip branch is a legitimate exit for non-code
        tickets and is declared out of scope for this barrier.
        """
        guard = self._import_guard()
        motor = tmp_path / "motor"
        init_git_repo(motor)

        payload = self._base_payload(motor, exit_code=0)
        payload["runner"] = "unittest"
        self._write_last_run(motor, payload)

        ok, diag = guard.assert_canonical_suite_green(motor, "documentation")

        assert ok is True, f"non-code skip must be unaffected: {diag}"
        assert diag.get("reason") == "deliverable_type_skip", diag


# ---------------------------------------------------------------------------
# WOT-2026-070s: un sello que ARRANCO antes del commit no puede haberlo probado.
#
# Medido 2026-09-18 en el handoff de WOT-2026-040i: un `last-run.json` con
# `status=finished`, `exit_code=0` y `tested_commit_sha == HEAD` -- los tres
# checks que habia -- paso el gate llevando `started_at` DOS HORAS ANTES del
# commit sellado. La corrida real del Builder (6521 tests, 0 fallos) nunca llego
# al sello, y el guard acredito otra.
# ---------------------------------------------------------------------------


class TestSealPredatesCommit:
    """The seal must not claim to have tested code that did not exist yet."""

    @staticmethod
    def _guard():
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    @staticmethod
    def _commit_with_date(repo: Path, iso: str) -> None:
        """Add a commit with a pinned COMMITTER date."""
        import os

        env = {**os.environ, "GIT_COMMITTER_DATE": iso, "GIT_AUTHOR_DATE": iso}
        (repo / "later.txt").write_text("x")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "dated"],
            cwd=repo,
            check=True,
            capture_output=True,
            env=env,
        )

    @staticmethod
    def _seal(repo: Path, **overrides: object) -> Path:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        data: dict[str, object] = {
            "status": "finished",
            "exit_code": 0,
            "level": "all",
            "args_mode": "default_discovery",
            "runner": "pytest",
            "tested_commit_sha": head,
            "passed": 6459,
            "stamp_scope": "provisional_at_run_start",
        }
        data.update(overrides)
        path = repo / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_seal_started_before_commit_is_rejected(self, tmp_path: Path) -> None:
        """The temporal impossibility measured on 2026-09-18 must now block."""
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._commit_with_date(repo, "2026-06-15T12:00:00+0000")
        self._seal(repo, started_at="2026-06-15T11:00:00+00:00")

        ok, diag = self._guard().assert_canonical_suite_green(repo, "code")

        assert ok is False, f"a seal predating its commit must block: {diag}"
        assert diag["reason"] == "seal_predates_commit", diag

    def test_seal_started_after_commit_passes(self, tmp_path: Path) -> None:
        """Positive control: the normal case must never be blocked."""
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._commit_with_date(repo, "2026-06-15T12:00:00+0000")
        self._seal(repo, started_at="2026-06-15T12:05:00+00:00")

        ok, diag = self._guard().assert_canonical_suite_green(repo, "code")

        assert ok is True, f"a seal started after its commit must pass: {diag}"

    def test_z_suffix_is_accepted(self, tmp_path: Path) -> None:
        """Both UTC spellings must compare by INSTANT, not by ASCII order.

        Regression guard for the bug this barrier hit while being written:
        `datetime.fromisoformat` before Python 3.11 rejects the `Z` suffix that
        git emits, so without normalisation the check fell through its
        fail-open branch and NEVER fired. The positive control alone would not
        have caught it -- the legitimate case passed either way.
        """
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._commit_with_date(repo, "2026-06-15T12:00:00+0000")
        self._seal(repo, started_at="2026-06-15T12:05:00Z")

        ok, diag = self._guard().assert_canonical_suite_green(repo, "code")

        assert ok is True, f"the Z spelling must be accepted: {diag}"

    def test_missing_started_at_fails_open(self, tmp_path: Path) -> None:
        """An absent timestamp must not become a new single point of failure."""
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._commit_with_date(repo, "2026-06-15T12:00:00+0000")
        self._seal(repo)

        ok, diag = self._guard().assert_canonical_suite_green(repo, "code")

        assert ok is True, f"a seal without started_at must not be blocked: {diag}"

    def test_subsecond_precision_compares_by_instant(self, tmp_path: Path) -> None:
        """Sub-second precision must compare by INSTANT, not by ASCII order.

        Bucle L1180, MEDIDO: comparing the normalised ISO strings inverts the
        result when one side carries microseconds and the other does not --
        `"2026-06-15T12:00:00.500000Z" < "2026-06-15T12:00:00Z"` is True by
        ASCII (`.` is 0x2E, `Z` is 0x5A) while the instant is LATER. It fails
        both ways: blocking a legitimate handoff, and letting through the very
        seal this barrier exists to catch. `git %cI` emits no sub-seconds, but
        the seal's `started_at` can, so the case is reachable in production.

        Here the seal starts 0.5s AFTER the commit: it must PASS.
        """
        repo = tmp_path / "repo"
        init_git_repo(repo)
        self._commit_with_date(repo, "2026-06-15T12:00:00+0000")
        self._seal(repo, started_at="2026-06-15T12:00:00.500000+00:00")

        ok, diag = self._guard().assert_canonical_suite_green(repo, "code")

        assert ok is True, (
            f"a seal 0.5s AFTER its commit must pass; string comparison would "
            f"have blocked it: {diag}"
        )


# =============================================================================
# WOT-2026-067c: the review checkpoint accepts an ancestor tag of HEAD whose
# commit subject names the ticket.
# =============================================================================


class TestCheckpointAncestorTagWOT2026067c:
    """The guard must not demand tag == HEAD when motor_checkpoint does not.

    Two guards of the same checkpoint demanded incompatible things:
    ``check_checkpoint_alignment`` required the tag to equal HEAD exactly,
    while ``motor_checkpoint.resolve_motor_checkpoint_files`` (WOT-2026-019q)
    requires the tag's commit subject to contain the ticket_id. Once any
    foreign commit lands on top of the delivery, the set satisfying BOTH was
    empty: HEAD does not name the ticket, and the commit that names it is no
    longer HEAD. The guard now accepts the same predicate 019q declared:
    tag == HEAD (legacy, zero-regression) OR (tag is an ancestor of HEAD AND
    its commit subject contains the ticket_id). "Ancestor of HEAD" keeps the
    door shut against any tag: dangling tags (amend, reset) stay rejected.
    """

    TICKET = "WOT-2026-067c"

    def _import_guard(self):
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    def _import_motor_checkpoint(self):
        sys.path.insert(0, str(SCRIPT_PATH.parent.parent / ".agent"))
        import motor_checkpoint

        return motor_checkpoint

    @staticmethod
    def _run_git(repo: Path, *args: str) -> str:
        r = subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        return r.stdout.strip()

    def _buried_delivery_repo(self, tmp_path: Path) -> tuple[Path, str, str]:
        """Build a repo whose ticket delivery is buried under foreign commits.

        Returns (repo, delivery_sha, foreign_ancestor_sha) where:
        - delivery_sha: commit whose subject names the ticket;
        - foreign_ancestor_sha: a direct ancestor of HEAD whose subject does
          NOT name the ticket (the mutation target);
        - HEAD: one commit further, with a fresh-green canonical-suite seal.
        """
        repo = tmp_path / "repo"
        init_git_repo(repo)

        commit_ticket_marker(repo, self.TICKET)
        delivery_sha = self._run_git(repo, "rev-parse", "HEAD")

        collab_dir = repo / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        (collab_dir / "work_plan.md").write_text(
            "# Work Plan\n\n## Files Likely Touched\n- `src/module.py`\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "add", ".agent"], cwd=repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "another flight: add .agent scaffolding"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        (repo / "notes.md").write_text("foreign work\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "notes.md"], cwd=repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "memory: promote unrelated lesson"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        foreign_ancestor_sha = self._run_git(repo, "rev-parse", "HEAD")

        # Fresh seal pinned to the FINAL HEAD, so every failure below is
        # attributable to the tag target alone (paired control).
        write_green_last_run(repo)
        return repo, delivery_sha, foreign_ancestor_sha

    def _run_cli(self, repo: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                self.TICKET,
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=repo,
        )

    def test_cli_buried_delivery_tag_on_ticket_commit_passes(
        self, tmp_path: Path
    ) -> None:
        """DoD(1): delivery buried + tag on the ticket commit -> valid: true."""
        repo, delivery_sha, _ = self._buried_delivery_repo(tmp_path)
        create_checkpoint_tag_at(repo, f"checkpoint/review-{self.TICKET}", delivery_sha)

        result = self._run_cli(repo)

        assert result.returncode == 0, result.stdout
        output = json.loads(result.stdout)
        assert output["valid"] is True
        assert output["missing_checkpoint"] is False
        assert output["checkpoint_misaligned"] is False
        assert output["checkpoint_tag"] == f"checkpoint/review-{self.TICKET}"

    def test_cli_mutation_tag_on_ancestor_without_ticket_subject_blocks(
        self, tmp_path: Path
    ) -> None:
        """DoD(2) MUTATION-VERIFY: ancestor tag with wrong subject still fails.

        Paired control against the test above: identical repo, identical seal,
        identical tree - only the tag target changes (a foreign ancestor whose
        subject does not name the ticket). Everything else must stay green so
        the block is attributable to the subject gate, not to another barrier.
        """
        repo, _, foreign_ancestor_sha = self._buried_delivery_repo(tmp_path)
        create_checkpoint_tag_at(
            repo, f"checkpoint/review-{self.TICKET}", foreign_ancestor_sha
        )

        result = self._run_cli(repo)

        assert result.returncode == 1, result.stdout
        output = json.loads(result.stdout)
        assert output["valid"] is False
        assert output["missing_checkpoint"] is False
        assert output["checkpoint_misaligned"] is True
        # the pair: every other barrier is green, the subject gate is what bit
        assert output["dirty_tree"] is False
        assert (output["canonical_suite"] or {}).get("reason") == "fresh_green"

    def test_try_motor_tag_selects_latest_ticket_ancestor(self, tmp_path: Path) -> None:
        """M3 must target the latest first-parent commit naming the ticket."""
        repo, delivery_sha, _ = self._buried_delivery_repo(tmp_path)
        motor_checkpoint = self._import_motor_checkpoint()

        ok, error = motor_checkpoint.try_motor_tag(repo, self.TICKET, json_output=True)

        assert ok is True, error
        tagged_sha = self._run_git(
            repo, "rev-parse", f"checkpoint/review-{self.TICKET}^{{}}"
        )
        assert tagged_sha == delivery_sha
        resolved, files, error = motor_checkpoint.resolve_motor_checkpoint_files(
            repo, self.TICKET
        )
        assert resolved is True, error
        assert "ticket_marker" in " ".join(files)

    def test_try_motor_tag_fails_without_ticket_candidate(self, tmp_path: Path) -> None:
        """No candidate commit must fail and leave the checkpoint tag absent."""
        repo = tmp_path / "repo"
        init_git_repo(repo)
        (repo / "foreign.txt").write_text("foreign\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "foreign.txt"], cwd=repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "unrelated work"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        motor_checkpoint = self._import_motor_checkpoint()

        ok, error = motor_checkpoint.try_motor_tag(repo, self.TICKET, json_output=True)

        assert ok is False
        assert "checkpoint_target_not_found" in error
        tag_probe = subprocess.run(
            ["git", "rev-parse", f"checkpoint/review-{self.TICKET}^{{}}"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert tag_probe.returncode != 0

    def test_unit_tag_equal_head_stays_aligned_legacy(self, tmp_path: Path) -> None:
        """tag == HEAD keeps passing without a subject check (zero-regression).

        WOT-2026-067c relaxed only the tag != HEAD branch, mirroring the
        emitter's criterion ("acepte un tag QUE NO SEA HEAD cuando...").
        Requiring the subject even at HEAD would reject flows that pass today;
        subject enforcement at HEAD lives in motor_checkpoint (topology mode).
        """
        repo = tmp_path / "repo"
        init_git_repo(repo)
        (repo / "other.txt").write_text("x", encoding="utf-8")
        subprocess.run(
            ["git", "add", "other.txt"], cwd=repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "subject without any ticket id"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        create_checkpoint_tag(repo, f"checkpoint/review-{self.TICKET}")

        guard = self._import_guard()
        missing, misaligned = guard.check_checkpoint_alignment(repo, self.TICKET)

        assert (missing, misaligned) == (False, False)

    def test_unit_tag_on_ancestor_with_ticket_subject_aligned(
        self, tmp_path: Path
    ) -> None:
        """Unit-level: ancestor of HEAD + subject names ticket -> aligned."""
        repo, delivery_sha, _ = self._buried_delivery_repo(tmp_path)
        create_checkpoint_tag_at(repo, f"checkpoint/review-{self.TICKET}", delivery_sha)

        guard = self._import_guard()
        missing, misaligned = guard.check_checkpoint_alignment(repo, self.TICKET)

        assert (missing, misaligned) == (False, False)

    def test_unit_tag_on_ancestor_without_subject_misaligned(
        self, tmp_path: Path
    ) -> None:
        """Unit-level: ancestor of HEAD + subject lacks ticket -> misaligned."""
        repo, _, foreign_ancestor_sha = self._buried_delivery_repo(tmp_path)
        create_checkpoint_tag_at(
            repo, f"checkpoint/review-{self.TICKET}", foreign_ancestor_sha
        )

        guard = self._import_guard()
        missing, misaligned = guard.check_checkpoint_alignment(repo, self.TICKET)

        assert (missing, misaligned) == (False, True)

    def test_unit_tag_on_non_ancestor_is_misaligned(self, tmp_path: Path) -> None:
        """The door stays shut: a tag on a commit outside HEAD's history fails.

        Reproduced with ``reset --hard`` (the same shape the amend incident
        ``obs-amend-over-approved-commit-invalidates-checkpoint`` left behind:
        the tag keeps pointing at an orphan commit that is no longer an
        ancestor of HEAD).
        """
        repo = tmp_path / "repo"
        init_git_repo(repo)
        commit_ticket_marker(repo, self.TICKET)
        create_checkpoint_tag(repo, f"checkpoint/review-{self.TICKET}")
        self._run_git(repo, "reset", "--hard", "HEAD~1")

        guard = self._import_guard()
        missing, misaligned = guard.check_checkpoint_alignment(repo, self.TICKET)

        assert (missing, misaligned) == (False, True)


# =============================================================================
# Tests WOT-2026-042r: archive surface excused from dirty-tree
# =============================================================================


def test_archive_surface_excused_from_dirty_tree() -> None:
    """archive/ observations file modified -> NOT reported as dirty.

    WOT-2026-042r eje (iii): `.agent/runtime/memory/archive/` is excused from
    the dirty-tree check (it is a versioned portable vehicle, git-tracked).
    The guard must NOT list it in `dirty_files` and `dirty_tree` must remain
    False when the only dirty file is inside archive/.

    MUTATION: removing the LIVE_SURFACES_REL entry makes the archive REappear
    in dirty_files (red).
    """
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "archive_guard"
        init_git_repo(repo)

        # Create an archive file and make it git-tracked
        archive_dir = repo / ".agent" / "runtime" / "memory" / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        obs_file = archive_dir / "observations.2026-10.txt"
        obs_file.write_text("# initial\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add archive file"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Modify the archive file (now dirty)
        obs_file.write_text("# modified\n", encoding="utf-8")

        # Run the guard
        guard = __import__("scripts.pre_handoff_guard", fromlist=["run_guard"])
        result = guard.run_guard(repo, "WOT-2026-999a")

        # Assert: archive file NOT in dirty_files, dirty_tree False
        dirty_files = set(result.get("dirty_files", []))
        assert not any("observations.2026-10.txt" in f for f in dirty_files)
        assert result["dirty_tree"] is False


def test_archive_surface_reappears_when_excuse_removed() -> None:
    """Mutation: remove the LIVE_SURFACES_REL entry -> archive reappears as dirty.

    WOT-2026-042r: this proves the test measures the right thing.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "archive_mutation"
        init_git_repo(repo)

        archive_dir = repo / ".agent" / "runtime" / "memory" / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        obs_file = archive_dir / "observations.2026-10.txt"
        obs_file.write_text("# initial\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Add archive file"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        obs_file.write_text("# modified\n", encoding="utf-8")

        # Import guard, temporarily remove archive from LIVE_SURFACES_REL
        guard = __import__("scripts.pre_handoff_guard", fromlist=["run_guard"])
        original = list(guard.LIVE_SURFACES_REL)
        guard.LIVE_SURFACES_REL.discard(".agent/runtime/memory/archive/")
        try:
            result = guard.run_guard(repo, "WOT-2026-999a")
            dirty_files = set(result.get("dirty_files", []))
            assert result["dirty_tree"] is True
            # Check the archive file appears as dirty (not just the directory name)
            assert any("observations.2026-10.txt" in f for f in dirty_files)
        finally:
            guard.LIVE_SURFACES_REL.clear()
            guard.LIVE_SURFACES_REL.update(original)


# =============================================================================
# WOT-2026-098a: the M3 checkpoint is looked up where the deliverable lands
# (delivery_authority), not always in project_root.
# =============================================================================


class TestCheckpointResolvesDeliveryAuthorityWOT2026098a:
    """``run_guard`` must resolve the tag root via ``resolve_delivery_root``.

    Topology: ``project_root`` is the destination, ``motor_root`` the engine.
    ``--pre-handoff`` creates ``checkpoint/review-<ticket>`` in the repo that
    ``delivery_authority`` names; the guard used to look for it in
    ``project_root`` always, so a ``repo_motor`` ticket reported
    ``missing_checkpoint`` right after a successful ``--pre-handoff``.
    """

    TICKET = "WOT-2026-098a"

    @staticmethod
    def _import_guard():
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard

    def _repos(self, tmp_path: Path, authority: str) -> tuple[Path, Path]:
        """Return (destino, motor): both git repos, no tag in either yet.

        The destination carries the active work_plan declaring *authority*;
        the motor holds a commit naming the ticket. Every other barrier is
        out of play (``defer_suite_check``) so only the tag root can bite.
        """
        destino = tmp_path / "destino"
        init_git_repo(destino)
        collab = destino / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# Work Plan\n\n## Metadata\n"
            f"- **delivery_authority:** {authority}\n"
            "- **deliverable_type:** documentation\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "add", "."], cwd=destino, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", f"{self.TICKET}: plan"],
            cwd=destino,
            check=True,
            capture_output=True,
        )
        motor = tmp_path / "motor"
        init_git_repo(motor)
        commit_ticket_marker(motor, self.TICKET)
        return destino, motor

    def _guard(self, destino: Path, motor: Path | None) -> dict:
        return self._import_guard().run_guard(
            destino, self.TICKET, motor_root=motor, defer_suite_check=True
        )

    def test_repo_motor_tag_only_in_motor_is_found(self, tmp_path: Path) -> None:
        """DoD (b): repo_motor + tag only in motor -> missing_checkpoint False."""
        destino, motor = self._repos(tmp_path, "repo_motor")
        create_checkpoint_tag(motor, f"checkpoint/review-{self.TICKET}")

        result = self._guard(destino, motor)

        assert result["missing_checkpoint"] is False
        assert result["checkpoint_misaligned"] is False
        assert result["checkpoint_tag"] == f"checkpoint/review-{self.TICKET}"

    def test_repo_motor_head_tag_without_subject_is_misaligned(
        self, tmp_path: Path
    ) -> None:
        """External motor topology must enforce the ticket subject at HEAD."""
        destino, motor = self._repos(tmp_path, "repo_motor")
        (motor / "foreign.txt").write_text("foreign\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "foreign.txt"], cwd=motor, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "unrelated work"],
            cwd=motor,
            check=True,
            capture_output=True,
        )
        create_checkpoint_tag(motor, f"checkpoint/review-{self.TICKET}")

        result = self._guard(destino, motor)

        assert result["valid"] is False
        assert result["missing_checkpoint"] is False
        assert result["checkpoint_misaligned"] is True

    def test_repo_motor_tag_only_in_destino_is_not_consulted(
        self, tmp_path: Path
    ) -> None:
        """A mirror tag in the destino must not satisfy a repo_motor ticket."""
        destino, motor = self._repos(tmp_path, "repo_motor")
        create_checkpoint_tag(destino, f"checkpoint/review-{self.TICKET}")

        result = self._guard(destino, motor)

        assert result["missing_checkpoint"] is True
        assert result["valid"] is False

    def test_repo_destino_control_negative_still_uses_project_root(
        self, tmp_path: Path
    ) -> None:
        """DoD (d): repo_destino -> tag in destino found, tag only in motor not."""
        destino, motor = self._repos(tmp_path, "repo_destino")
        create_checkpoint_tag(destino, f"checkpoint/review-{self.TICKET}")
        assert self._guard(destino, motor)["missing_checkpoint"] is False

        destino2, motor2 = self._repos(tmp_path / "second", "repo_destino")
        create_checkpoint_tag(motor2, f"checkpoint/review-{self.TICKET}")
        assert self._guard(destino2, motor2)["missing_checkpoint"] is True

    def test_repo_motor_without_tag_anywhere_still_blocks(self, tmp_path: Path) -> None:
        """The fix must not turn the gate into a no-op: absent tag -> missing."""
        destino, motor = self._repos(tmp_path, "repo_motor")

        result = self._guard(destino, motor)

        assert result["missing_checkpoint"] is True
        assert result["valid"] is False

    def test_repo_motor_misaligned_tag_in_motor_is_judged_against_motor(
        self, tmp_path: Path
    ) -> None:
        """Alignment is evaluated in the resolved root, not only existence."""
        destino, motor = self._repos(tmp_path, "repo_motor")
        create_checkpoint_tag(motor, f"checkpoint/review-{self.TICKET}")
        (motor / "notes.md").write_text("foreign\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=motor, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "unrelated work"],
            cwd=motor,
            check=True,
            capture_output=True,
        )
        # tag sits on the ticket commit? no: it sits on HEAD~1 = ticket commit.
        # Re-point it to the initial commit, whose subject does not name it.
        first = subprocess.run(
            ["git", "rev-list", "--max-parents=0", "HEAD"],
            cwd=motor,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "tag", "-d", f"checkpoint/review-{self.TICKET}"],
            cwd=motor,
            check=True,
            capture_output=True,
        )
        create_checkpoint_tag_at(motor, f"checkpoint/review-{self.TICKET}", first)

        result = self._guard(destino, motor)

        assert result["missing_checkpoint"] is False
        assert result["checkpoint_misaligned"] is True

    def test_repo_motor_without_motor_root_falls_back_to_project_root(
        self, tmp_path: Path
    ) -> None:
        """Standalone: motor_root None -> project_root (resolve_delivery_root)."""
        destino, _ = self._repos(tmp_path, "repo_motor")
        create_checkpoint_tag(destino, f"checkpoint/review-{self.TICKET}")

        result = self._guard(destino, None)

        assert result["missing_checkpoint"] is False


class TestWOT2026099aCommitWindows:
    """WOT-2026-099a DoD: visible commit windows are measured fail-closed."""

    ticket = "WOT-2026-099a"

    @staticmethod
    def _guard(repo: Path, ticket: str = "WOT-2026-099a", **kwargs):
        sys.path.insert(0, str(SCRIPT_PATH.parent))
        import pre_handoff_guard

        return pre_handoff_guard.assert_ticket_commit_visible(
            ticket_id=ticket, deliverable_type="code", motor_root=repo, **kwargs
        )

    def _position_25(self, tmp_path: Path) -> tuple[Path, list[str]]:
        commits = [(self.ticket, {"ticket.py": b"ticket\n"})]
        commits += [(f"other-{i}", {f"other-{i}.txt": b"other\n"}) for i in range(24)]
        repo = tmp_path / "repo"
        shas = history_repo(repo, commits)
        return repo, shas

    def test_099a_c01_ticket_at_25_unpublished_passes(self, tmp_path: Path) -> None:
        """WOT-2026-099a DoD c-01: position 25 is found in origin/main..HEAD."""
        repo, shas = self._position_25(tmp_path)
        set_origin_main(repo, first_commit(repo))
        position = (
            subprocess.run(
                ["git", "-C", str(repo), "rev-list", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.split("\n")
            .index(shas[0])
            + 1
        )
        assert position == 25
        assert self._guard(repo) == (
            True,
            {
                "commit_visible_required": True,
                "reason": "commit_visible",
                "ticket_id": self.ticket,
            },
        )

    def test_099a_c04_published_ancestor_outside_window_blocks(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-099a DoD c-04: a published distant ancestor is rejected."""
        repo, shas = self._position_25(tmp_path)
        set_origin_main(repo, shas[-1])
        ok, diag = self._guard(repo)
        assert ok is False
        assert diag["reason"] == "no_visible_commit"
        assert diag["commit_visible_error"] == (
            "No commit in the last 20 repo_motor commits or in origin/main..HEAD names "
            "WOT-2026-099a: a code/mixed packet must carry a visible productive commit."
        )

    def test_099a_c05_absent_ticket_blocks(self, tmp_path: Path) -> None:
        """WOT-2026-099a DoD c-05: an absent ticket is rejected."""
        repo, _ = self._position_25(tmp_path)
        set_origin_main(
            repo,
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip(),
        )
        ok, diag = self._guard(repo, "WOT-2026-999z")
        assert ok is False
        assert diag["reason"] == "no_visible_commit"

    def test_099a_c06_missing_origin_inside_window_passes(self, tmp_path: Path) -> None:
        """WOT-2026-099a DoD c-06: no origin/main is explicit on success."""
        repo = tmp_path / "repo"
        history_repo(repo, [(self.ticket, {"ticket.py": b"ticket\n"})])
        ok, diag = self._guard(repo)
        assert ok is True
        assert diag["origin_main_missing"] is True

    def test_099a_c06_missing_origin_outside_window_blocks(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-099a DoD c-06: no origin/main still uses only 20 commits."""
        repo, _ = self._position_25(tmp_path)
        ok, diag = self._guard(repo)
        assert ok is False
        assert diag["commit_visible_error"] == (
            "No commit in the last 20 repo_motor commits names WOT-2026-099a "
            "(origin/main not found: unpublished range not checked): a code/mixed "
            "packet must carry a visible productive commit."
        )

    @pytest.mark.parametrize("failure", ["rev_parse", "range_log", "timeout"])
    def test_099a_c07_git_failures_block_and_are_requested(
        self, tmp_path: Path, failure: str
    ) -> None:
        """WOT-2026-099a DoD c-07: each git failure is observed and blocks."""
        repo = tmp_path / "repo"
        history_repo(
            repo,
            [
                (self.ticket, {"ticket.py": b"ticket\n"}),
                ("other", {"other.txt": b"x\n"}),
            ],
        )
        calls: list[list[str]] = []

        def run_fn(args, **kwargs):
            calls.append(args)
            if failure == "rev_parse" and args[1:3] == ["rev-parse", "--verify"]:
                return subprocess.CompletedProcess(args, 128, "", "bad rev-parse")
            if failure in {"range_log", "timeout"} and "origin/main..HEAD" in args:
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(args, 30)
                return subprocess.CompletedProcess(args, 128, "", "bad range")
            return subprocess.run(args, **kwargs)

        set_origin_main(
            repo,
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip(),
        )
        ok, diag = self._guard(repo, run_fn=run_fn)
        assert ok is False
        assert (
            diag["reason"]
            == {
                "rev_parse": "git_rev_parse_nonzero",
                "range_log": "git_log_nonzero",
                "timeout": "git_log_failed",
            }[failure]
        )
        failing_order = (
            ["rev-parse", "--verify"]
            if failure == "rev_parse"
            else [
                "log",
                "--oneline",
                "--no-abbrev-commit",
                "--no-decorate",
                "--no-color",
                "origin/main..HEAD",
            ]
        )
        assert any(all(part in call for part in failing_order) for call in calls)
        expected_error = (
            "git rev-parse" if failure == "rev_parse" else "git log origin/main..HEAD"
        )
        assert expected_error in diag["commit_visible_error"]

    def test_099a_c08_cli_from_other_folder(self, tmp_path: Path) -> None:
        """WOT-2026-099a DoD c-08: CLI finds the helper from another folder."""
        repo, _shas = self._position_25(tmp_path)
        set_origin_main(repo, first_commit(repo))
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--project-root",
                str(repo),
                "--ticket-id",
                self.ticket,
                "--json",
                "--defer-suite-check",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        data = json.loads(result.stdout)
        assert data["commit_visible"]["reason"] == "commit_visible"

    def test_099a_c08_import_with_only_scripts_in_path(self, tmp_path: Path) -> None:
        """WOT-2026-099a DoD c-08: scripts-only sys.path import succeeds."""
        repo, _shas = self._position_25(tmp_path)
        set_origin_main(repo, first_commit(repo))
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        code = (
            "import sys; sys.path.insert(0, r'" + str(SCRIPT_PATH.parent) + "'); "
            "import pre_handoff_guard; print(pre_handoff_guard.assert_ticket_commit_visible("
            f"ticket_id='{self.ticket}', deliverable_type='code', motor_root=__import__('pathlib').Path(r'{repo}'))[1]['reason'])"
        )
        isolated = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert isolated.returncode == 0
        assert isolated.stdout.strip() == "commit_visible"

    def test_099a_c01_subjects_in_other_encodings(self, tmp_path: Path) -> None:
        """WOT-2026-099a DoD c-01: replacement subjects outside 20 do not break lookup."""
        repo = tmp_path / "encoding"
        commits = [(self.ticket, {"ticket.py": b"ticket\n"})]
        commits += [
            ("I\u00cd-no-ticket", {"accent.txt": b"x"}),
            (b"\xcd-no-ticket", {"byte.txt": b"x"}),
        ]
        commits += [(f"other-{i}", {f"other-{i}.txt": b"x"}) for i in range(22)]
        history_repo(repo, commits)
        set_origin_main(repo, first_commit(repo))
        log_shas = subprocess.run(
            ["git", "-C", str(repo), "rev-list", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split("\n")
        ticket_sha = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=%H", "--grep", self.ticket, "-1"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert log_shas.index(ticket_sha) + 1 == 25
        ok, diag = self._guard(repo, self.ticket)
        assert ok is True
        assert diag["reason"] == "commit_visible"

    def test_099a_c05_branch_named_as_ticket_does_not_count(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-099a DoD c-05: branch decoration cannot satisfy subject matching."""
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "log.decorate")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "short")
        decorated = tmp_path / "decorated"
        history_repo(decorated, [("unrelated", {"a.txt": b"x"})])
        subprocess.run(["git", "-C", str(decorated), "branch", self.ticket], check=True)
        ok, diag = self._guard(decorated, self.ticket)
        assert ok is False
        assert diag["reason"] == "no_visible_commit"
