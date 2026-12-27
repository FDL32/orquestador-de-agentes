"""Unit tests for install_agent_system.py.

Covers:
- parse_wing_sections: wing header parsing and legacy retrocompat
- merge_memory_rules: engine/meta updated, project preserved, idempotency
- sync_memory_rules: dry-run, missing source, file creation, no L1/L3 touch
- copy_project_template: guard (no overwrite), prefix substitution, dry-run,
  missing template
- write_motor_destination_link: ticket_prefix preservation on re-sync
"""

from __future__ import annotations

import ast
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import scripts.install_agent_system as ias
from scripts.install_agent_system import (
    TEMPLATE_ROOT,
    copy_destination_bootstrap,
    copy_gitleaks_config,
    copy_project_template,
    copy_tree,
    detect_destination_residues,
    ensure_destination_projections_ignored,
    get_motor_head_sha,
    install_agent_system,
    merge_memory_rules,
    parse_wing_sections,
    prune_residues,
    read_manifest_allowlist,
    sync_agent_system,
    sync_memory_rules,
    untrack_ignored_projections,
    write_motor_destination_link,
)


# ---------------------------------------------------------------------------
# parse_wing_sections
# ---------------------------------------------------------------------------


def test_parse_wing_sections_empty_content():
    assert parse_wing_sections("") == {}
    assert parse_wing_sections("   \n  ") == {}


def test_parse_wing_sections_no_wings_retrocompat():
    """Legacy file without Wing headers → entire content maps to 'project'."""
    content = "## Domain: python-hygiene\n\n- Use pathlib\n"
    sections = parse_wing_sections(content)
    assert set(sections.keys()) == {"project"}
    assert "python-hygiene" in sections["project"]


def test_parse_wing_sections_with_wings():
    content = textwrap.dedent("""\
        ## Wing: engine
        ### Domain: architecture
        - Rule A

        ## Wing: meta
        ### Domain: workflow
        - Rule B

        ## Wing: project
        ### Domain: local
        - Rule C
    """)
    sections = parse_wing_sections(content)
    assert set(sections.keys()) == {"engine", "meta", "project"}
    assert "architecture" in sections["engine"]
    assert "workflow" in sections["meta"]
    assert "local" in sections["project"]


def test_parse_wing_sections_normalises_to_lowercase():
    content = "## Wing: Engine\n### Domain: d\n- rule\n"
    sections = parse_wing_sections(content)
    assert "engine" in sections


def test_parse_wing_sections_only_engine():
    content = "## Wing: engine\n### Domain: d\n- rule\n"
    sections = parse_wing_sections(content)
    assert sections.keys() == {"engine"}


# ---------------------------------------------------------------------------
# merge_memory_rules
# ---------------------------------------------------------------------------

ENGINE_BLOCK = "## Wing: engine\n### Domain: arch\n- Eng rule\n"
META_BLOCK = "## Wing: meta\n### Domain: workflow\n- Meta rule\n"
PROJECT_BLOCK = "## Wing: project\n### Domain: local\n- Local rule\n"

FULL_SOURCE = ENGINE_BLOCK + "\n" + META_BLOCK
FULL_DEST = PROJECT_BLOCK


def test_merge_preserves_project_wing():
    result = merge_memory_rules(FULL_SOURCE, FULL_DEST)
    assert "local" in result
    assert "Local rule" in result


def test_merge_updates_engine_wing():
    result = merge_memory_rules(FULL_SOURCE, FULL_DEST)
    assert "arch" in result
    assert "Eng rule" in result


def test_merge_updates_meta_wing():
    result = merge_memory_rules(FULL_SOURCE, FULL_DEST)
    assert "workflow" in result
    assert "Meta rule" in result


def test_merge_canonical_order():
    """Engine must appear before meta, meta before project."""
    result = merge_memory_rules(FULL_SOURCE, FULL_DEST)
    eng_pos = result.index("## Wing: engine")
    meta_pos = result.index("## Wing: meta")
    proj_pos = result.index("## Wing: project")
    assert eng_pos < meta_pos < proj_pos


def test_merge_idempotent():
    """Applying merge twice produces the same output."""
    first_pass = merge_memory_rules(FULL_SOURCE, FULL_DEST)
    second_pass = merge_memory_rules(FULL_SOURCE, first_pass)
    assert first_pass == second_pass


def test_merge_empty_dest():
    """When dest has no content, only engine/meta wings from source are written."""
    result = merge_memory_rules(FULL_SOURCE, "")
    assert "Eng rule" in result
    assert "Meta rule" in result
    # No project section expected
    assert "## Wing: project" not in result


def test_merge_legacy_dest_kept_as_project():
    """Legacy dest without Wing headers gets treated as project."""
    legacy_dest = "## Domain: old-domain\n- old rule\n"
    result = merge_memory_rules(FULL_SOURCE, legacy_dest)
    # Engine/meta from source present
    assert "Eng rule" in result
    # Legacy content preserved under project wing
    assert "old rule" in result


def test_merge_does_not_copy_project_from_source():
    """Source may have a project wing, but it must NOT override dest project."""
    source_with_project = (
        ENGINE_BLOCK
        + "\n"
        + "## Wing: project\n### Domain: source-proj\n- Source proj rule\n"
    )
    result = merge_memory_rules(source_with_project, PROJECT_BLOCK)
    # Dest project wing preserved
    assert "Local rule" in result
    # Source project wing not injected
    assert "Source proj rule" not in result


def test_merge_empty_source_returns_dest():
    """When source has no content, dest is unchanged."""
    result = merge_memory_rules("", PROJECT_BLOCK)
    assert result == PROJECT_BLOCK


# ---------------------------------------------------------------------------
# sync_memory_rules
# ---------------------------------------------------------------------------


def test_sync_memory_rules_dry_run(tmp_path, capsys):
    template_agent = tmp_path / "template" / ".agent"
    src_mem = template_agent / "runtime" / "memory"
    src_mem.mkdir(parents=True)
    (src_mem / "memory_rules.md").write_text(ENGINE_BLOCK, encoding="utf-8")

    project_agent = tmp_path / "dest" / ".agent"
    project_agent.mkdir(parents=True)

    sync_memory_rules(template_agent, project_agent, dry_run=True)
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    # File must NOT be created
    assert not (project_agent / "runtime" / "memory" / "memory_rules.md").exists()


def test_sync_memory_rules_missing_source_skips(tmp_path, capsys):
    template_agent = tmp_path / "template" / ".agent"
    template_agent.mkdir(parents=True)

    project_agent = tmp_path / "dest" / ".agent"
    project_agent.mkdir(parents=True)

    sync_memory_rules(template_agent, project_agent)
    out = capsys.readouterr().out
    assert "skipping" in out.lower()


def test_sync_memory_rules_creates_dest_when_absent(tmp_path):
    template_agent = tmp_path / "template" / ".agent"
    src_mem = template_agent / "runtime" / "memory"
    src_mem.mkdir(parents=True)
    (src_mem / "memory_rules.md").write_text(ENGINE_BLOCK, encoding="utf-8")

    project_agent = tmp_path / "dest" / ".agent"
    project_agent.mkdir(parents=True)

    sync_memory_rules(template_agent, project_agent)
    dest_rules = project_agent / "runtime" / "memory" / "memory_rules.md"
    assert dest_rules.exists()
    assert "Eng rule" in dest_rules.read_text(encoding="utf-8")


def test_sync_memory_rules_does_not_touch_observations(tmp_path):
    """observations.jsonl in dest must be untouched."""
    template_agent = tmp_path / "template" / ".agent"
    src_mem = template_agent / "runtime" / "memory"
    src_mem.mkdir(parents=True)
    (src_mem / "memory_rules.md").write_text(ENGINE_BLOCK, encoding="utf-8")

    project_agent = tmp_path / "dest" / ".agent"
    dest_mem = project_agent / "runtime" / "memory"
    dest_mem.mkdir(parents=True)
    obs = dest_mem / "observations.jsonl"
    obs.write_text('{"signal": "keep me"}\n', encoding="utf-8")

    sync_memory_rules(template_agent, project_agent)

    assert obs.read_text(encoding="utf-8") == '{"signal": "keep me"}\n'


def test_sync_memory_rules_does_not_touch_profile(tmp_path):
    """memory_profile.md in dest must be untouched."""
    template_agent = tmp_path / "template" / ".agent"
    src_mem = template_agent / "runtime" / "memory"
    src_mem.mkdir(parents=True)
    (src_mem / "memory_rules.md").write_text(ENGINE_BLOCK, encoding="utf-8")

    project_agent = tmp_path / "dest" / ".agent"
    dest_mem = project_agent / "runtime" / "memory"
    dest_mem.mkdir(parents=True)
    profile = dest_mem / "memory_profile.md"
    profile.write_text("# My Profile\n", encoding="utf-8")

    sync_memory_rules(template_agent, project_agent)

    assert profile.read_text(encoding="utf-8") == "# My Profile\n"


def test_sync_memory_rules_idempotent(tmp_path):
    """Running sync twice produces the same file."""
    template_agent = tmp_path / "template" / ".agent"
    src_mem = template_agent / "runtime" / "memory"
    src_mem.mkdir(parents=True)
    (src_mem / "memory_rules.md").write_text(FULL_SOURCE, encoding="utf-8")

    project_agent = tmp_path / "dest" / ".agent"
    dest_mem = project_agent / "runtime" / "memory"
    dest_mem.mkdir(parents=True)
    dest_rules = dest_mem / "memory_rules.md"
    dest_rules.write_text(PROJECT_BLOCK, encoding="utf-8")

    sync_memory_rules(template_agent, project_agent)
    after_first = dest_rules.read_text(encoding="utf-8")

    sync_memory_rules(template_agent, project_agent)
    after_second = dest_rules.read_text(encoding="utf-8")

    assert after_first == after_second


# ---------------------------------------------------------------------------
# copy_project_template
# ---------------------------------------------------------------------------


# WOT-2026-148a: sync_memory_rules refuses a dangling link as the target


def test_148a_sync_memory_rules_refuses_dangling_link(tmp_path):
    """(c) .agent/runtime/memory/memory_rules.md itself is a symlink ->
    the write_text must be refused before overwriting the target (e.g. agents.json).
    Before the fix write_text followed the link and wrote memory rules into
    the external file."""
    template_agent = tmp_path / "template" / ".agent"
    src_mem = template_agent / "runtime" / "memory"
    src_mem.mkdir(parents=True)
    (src_mem / "memory_rules.md").write_text(ENGINE_BLOCK, encoding="utf-8")

    project_agent = tmp_path / "dest" / ".agent"
    project_agent.mkdir(parents=True)
    dest_mem = project_agent / "runtime" / "memory"
    dest_mem.mkdir(parents=True)

    # memory_rules.md is a symlink pointing outside .agent/
    outside = tmp_path / "outside_mem"
    outside.mkdir()
    (outside / "agents.json").write_text("{}", encoding="utf-8")
    link = dest_mem / "memory_rules.md"
    _make_file_link_140a(link, outside / "agents.json")
    before = _tree_140a(outside)

    with pytest.raises(OSError, match="symlink o junction"):
        sync_memory_rules(template_agent, project_agent)

    assert _tree_140a(outside) == before


# ---------------------------------------------------------------------------
def _write_template(tmp_path: Path, content: str | None = None) -> Path:
    """Helper: create a PROJECT_TEMPLATE.md in a templates/ dir under tmp_path."""
    template_dir = tmp_path / "agent_system" / "templates"
    template_dir.mkdir(parents=True)
    tpl = template_dir / "PROJECT_TEMPLATE.md"
    if content is None:
        content = (
            "# PROJECT.md - Project Manifest\n"
            "Ticket prefix: XXX\n"
            "\n"
            "## Stack\n"
            "- Python\n"
        )
    tpl.write_text(content, encoding="utf-8")
    return tpl


TEMPLATE_WITH_PREFIX = (
    "# PROJECT.md - Project Manifest\nTicket prefix: XXX\n\n## Stack\n- Python\n"
)


def test_copy_project_template_creates_file(tmp_path):
    """Template is copied to destination as PROJECT.md when not present."""
    _write_template(tmp_path, TEMPLATE_WITH_PREFIX)
    dest = tmp_path / "dest"
    dest.mkdir()

    result = copy_project_template(
        template_root=tmp_path, destination_root=dest, prefix=None
    )

    assert result is True
    project_md = dest / "PROJECT.md"
    assert project_md.exists()
    assert "Ticket prefix: XXX" in project_md.read_text(encoding="utf-8")


def test_copy_project_template_guard_no_overwrite(tmp_path):
    """Existing PROJECT.md must NOT be overwritten (guard)."""
    _write_template(tmp_path, TEMPLATE_WITH_PREFIX)
    dest = tmp_path / "dest"
    dest.mkdir()
    project_md = dest / "PROJECT.md"
    original_content = "# My Custom Project\nTicket prefix: CUSTOM\n"
    project_md.write_text(original_content, encoding="utf-8")

    result = copy_project_template(
        template_root=tmp_path, destination_root=dest, prefix="NEW"
    )

    assert result is False
    assert project_md.read_text(encoding="utf-8") == original_content


def test_copy_project_template_prefix_substitution(tmp_path):
    """--prefix WT substitutes Ticket prefix placeholder in deposited file."""
    _write_template(tmp_path, TEMPLATE_WITH_PREFIX)
    dest = tmp_path / "dest"
    dest.mkdir()

    result = copy_project_template(
        template_root=tmp_path, destination_root=dest, prefix="MYPROJ"
    )

    assert result is True
    content = (dest / "PROJECT.md").read_text(encoding="utf-8")
    assert "Ticket prefix: MYPROJ" in content
    assert "Ticket prefix: XXX" not in content


def test_copy_project_template_dry_run_does_not_write(tmp_path):
    """Dry-run must not create PROJECT.md."""
    _write_template(tmp_path, TEMPLATE_WITH_PREFIX)
    dest = tmp_path / "dest"
    dest.mkdir()

    result = copy_project_template(
        template_root=tmp_path, destination_root=dest, prefix="WT", dry_run=True
    )

    assert result is True
    assert not (dest / "PROJECT.md").exists()


def test_copy_project_template_missing_template(tmp_path, capsys):
    """Missing template file logs a warning and returns False."""
    dest = tmp_path / "dest"
    dest.mkdir()

    result = copy_project_template(
        template_root=tmp_path, destination_root=dest, prefix="WT"
    )

    assert result is False
    out = capsys.readouterr().out
    assert "WARN" in out
    assert "PROJECT_TEMPLATE.md not found" in out


# WOT-2026-148a: copy_project_template refuses a dangling link as target


def test_148a_copy_project_template_refuses_dangling_link(tmp_path):
    """PROJECT.md itself is a dangling symlink -> the write must be refused.
    Before the fix write_text followed it and wrote the template content to
    the external target."""
    _write_template(tmp_path, TEMPLATE_WITH_PREFIX)
    dest = tmp_path / "dest"
    dest.mkdir()
    outside = tmp_path / "outside_proj"
    outside.mkdir()
    link = dest / "PROJECT.md"
    _make_file_link_140a(link, outside / "keep.txt")
    before = _tree_140a(outside)

    with pytest.raises(OSError, match="symlink o junction"):
        copy_project_template(
            template_root=tmp_path, destination_root=dest, prefix="NEW"
        )

    assert _tree_140a(outside) == before


# ---------------------------------------------------------------------------
# INSTALLER_MANAGED_PATHS / detect_destination_residues
# ---------------------------------------------------------------------------


def _create_minimal_agent_dir(base: Path) -> Path:
    """Helper: create a minimal .agent/ directory with one canonical file."""
    agent = base / ".agent"
    config = agent / "config"
    config.mkdir(parents=True)
    (config / "hooks_config.json").write_text(
        '{"version": "1", "enabled": true}', encoding="utf-8"
    )
    return agent


def test_sync_twice_preserves_glossary(tmp_path):
    """glossary.md (installer-managed) must survive detect_destination_residues."""
    source_agent = _create_minimal_agent_dir(tmp_path / "source")
    dest_agent = _create_minimal_agent_dir(tmp_path / "dest")
    # Add glossary.md only in dest (simulating first install)
    (dest_agent / "glossary.md").write_text("# Glossary\n", encoding="utf-8")

    residues = detect_destination_residues(source_agent, dest_agent)
    residue_names = {r.as_posix() for r in residues}
    assert "glossary.md" not in residue_names, (
        f"glossary.md should be filtered by INSTALLER_MANAGED_PATHS, "
        f"got residues: {residue_names}"
    )


def test_sync_twice_preserves_microagents(tmp_path):
    """microagents/ directory (installer-managed) must survive detect_destination_residues."""
    source_agent = _create_minimal_agent_dir(tmp_path / "source")
    dest_agent = _create_minimal_agent_dir(tmp_path / "dest")
    # Add microagents/ only in dest (simulating first install)
    micro = dest_agent / "microagents"
    micro.mkdir(parents=True)
    (micro / "onboarding.md").write_text("# Onboarding\n", encoding="utf-8")

    residues = detect_destination_residues(source_agent, dest_agent)
    residue_names = {r.as_posix() for r in residues}
    assert "microagents" not in residue_names, (
        f"microagents should be filtered by INSTALLER_MANAGED_PATHS, "
        f"got residues: {residue_names}"
    )
    assert "microagents/onboarding.md" not in residue_names, (
        f"microagents/onboarding.md should be filtered, got residues: {residue_names}"
    )


def test_sync_preserves_user_modified_glossary(tmp_path):
    """Existing glossary with user modifications must not be touched by detect_destination_residues."""
    source_agent = _create_minimal_agent_dir(tmp_path / "source")
    dest_agent = _create_minimal_agent_dir(tmp_path / "dest")
    # Simulate user-modified glossary
    user_content = "# My Custom Glossary\nModified by user\n"
    (dest_agent / "glossary.md").write_text(user_content, encoding="utf-8")

    residues = detect_destination_residues(source_agent, dest_agent)
    assert "glossary.md" not in {r.as_posix() for r in residues}
    # The actual file content must not be changed by a sync
    assert (dest_agent / "glossary.md").read_text(encoding="utf-8") == user_content, (
        "User-modified glossary content must be preserved"
    )


def test_sync_prunes_real_unknown_residue(tmp_path):
    """A genuinely unknown file in dest (not installer-managed) IS detected as residue."""
    source_agent = _create_minimal_agent_dir(tmp_path / "source")
    dest_agent = _create_minimal_agent_dir(tmp_path / "dest")
    # Add a genuinely unknown cache file to dest
    (dest_agent / "some_random_cache.tmp").write_text("garbage", encoding="utf-8")

    residues = detect_destination_residues(source_agent, dest_agent)
    residue_names = {r.as_posix() for r in residues}
    assert "some_random_cache.tmp" in residue_names, (
        f"Unknown residue should be detected, got residues: {residue_names}"
    )


def test_sync_dry_run_reports_without_deleting(tmp_path):
    """Dry-run mode reports residues but does not delete them."""
    source_agent = _create_minimal_agent_dir(tmp_path / "source")
    dest_agent = _create_minimal_agent_dir(tmp_path / "dest")
    # Add a residue
    (dest_agent / "unknown.tmp").write_text("data", encoding="utf-8")

    residues = detect_destination_residues(source_agent, dest_agent)
    assert "unknown.tmp" in {r.as_posix() for r in residues}

    # Dry-run: should report but NOT delete
    pruned = prune_residues(dest_agent, residues, dry_run=True, interactive=False)
    # The pruning report should include the file
    pruned_names = {r.as_posix() for r in pruned}
    assert "unknown.tmp" in pruned_names
    # But the file must still exist
    assert (dest_agent / "unknown.tmp").exists(), "Dry-run must not delete files"


def test_prune_residues_skips_git_tracked_agent_docs_and_prunes_untracked(
    tmp_path, capsys
):
    """Strict prune must preserve tracked destino docs while pruning untracked residue."""
    source_root = tmp_path / "source"
    dest_root = tmp_path / "dest"
    source_agent = _create_minimal_agent_dir(source_root)
    dest_agent = _create_minimal_agent_dir(dest_root)

    subprocess.run(
        ["git", "init"],
        cwd=dest_root,
        check=True,
        capture_output=True,
        text=True,
    )

    docs_dir = dest_agent / "docs"
    docs_dir.mkdir(parents=True)
    tracked_doc = docs_dir / "resource_precedence.md"
    tracked_doc.write_text("# tracked deliverable\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", ".agent/docs/resource_precedence.md"],
        cwd=dest_root,
        check=True,
        capture_output=True,
        text=True,
    )

    untracked_dir = dest_agent / "tmp_cache"
    untracked_dir.mkdir()
    (untracked_dir / "garbage.txt").write_text("junk\n", encoding="utf-8")

    residues = detect_destination_residues(source_agent, dest_agent)
    residue_names = {r.as_posix() for r in residues}
    assert "docs" in residue_names
    assert "tmp_cache" in residue_names

    pruned = prune_residues(dest_agent, residues, dry_run=False, interactive=False)
    pruned_names = {r.as_posix() for r in pruned}

    assert "docs" not in pruned_names
    assert "tmp_cache" in pruned_names
    assert docs_dir.exists()
    assert tracked_doc.exists()
    assert not untracked_dir.exists()

    out = capsys.readouterr().out
    assert "[SKIP] residue is git-tracked" in out
    assert ".agent/docs" in out


def test_prune_residues_fails_safe_when_git_tracked_status_unknown(
    tmp_path, monkeypatch, capsys
):
    """If tracked status cannot be determined, prune must abort safely."""
    source_agent = _create_minimal_agent_dir(tmp_path / "source")
    dest_agent = _create_minimal_agent_dir(tmp_path / "dest")
    residue = dest_agent / "unknown.tmp"
    residue.write_text("data", encoding="utf-8")

    residues = detect_destination_residues(source_agent, dest_agent)
    assert "unknown.tmp" in {r.as_posix() for r in residues}

    monkeypatch.setattr(
        "scripts.install_agent_system._git_tracked_relpaths", lambda _: None
    )

    pruned = prune_residues(dest_agent, residues, dry_run=False, interactive=False)

    assert pruned == []
    assert residue.exists()
    out = capsys.readouterr().out
    assert "cannot determine git-tracked status" in out


# ---------------------------------------------------------------------------
# copy_tree - recursive allowlist
# ---------------------------------------------------------------------------


def test_copy_tree_does_not_copy_unallowlisted_child(tmp_path):
    """A child file not in the allowlist must NOT be copied even inside an allowed dir."""
    source = tmp_path / "source"
    config_dir = source / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "allowed.json").write_text("{}", encoding="utf-8")
    (config_dir / "secret.json").write_text("{}", encoding="utf-8")

    dest = tmp_path / "dest"
    dest.mkdir()

    allowlist = {".agent/config/allowed.json"}
    copied = copy_tree(source, dest, allowlist=allowlist)

    copied_names = {r.as_posix() for r in copied}
    # allowed.json should be copied
    assert "config/allowed.json" in copied_names, (
        f"allowed.json should be copied, got: {copied_names}"
    )
    # secret.json must NOT be copied (not in allowlist)
    assert "config/secret.json" not in copied_names, (
        f"secret.json should NOT be copied, got: {copied_names}"
    )
    assert not (dest / "config" / "secret.json").exists(), (
        "secret.json must not exist in destination"
    )
    # allowed.json should exist in dest
    assert (dest / "config" / "allowed.json").exists()


def test_copy_tree_copies_allowlisted_file(tmp_path):
    """An explicitly allowlisted file at root level IS copied."""
    source = tmp_path / "source"
    (source / "config").mkdir(parents=True)
    (source / "config" / "hooks_config.json").write_text(
        '{"version": "1"}', encoding="utf-8"
    )

    dest = tmp_path / "dest"
    dest.mkdir()

    allowlist = {".agent/config/hooks_config.json"}
    copied = copy_tree(source, dest, allowlist=allowlist)

    copied_names = {r.as_posix() for r in copied}
    assert "config/hooks_config.json" in copied_names
    assert (dest / "config" / "hooks_config.json").exists()


def test_copy_tree_copies_allowlisted_nested_child(tmp_path):
    """An allowlisted file nested inside subdirectories IS copied."""
    source = tmp_path / "source"
    deep = source / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "deep_file.json").write_text("{}", encoding="utf-8")

    dest = tmp_path / "dest"
    dest.mkdir()

    allowlist = {".agent/a/b/c/deep_file.json"}
    copied = copy_tree(source, dest, allowlist=allowlist)

    copied_names = {r.as_posix() for r in copied}
    assert "a/b/c/deep_file.json" in copied_names, (
        f"Nested allowlisted file should be copied, got: {copied_names}"
    )
    assert (dest / "a" / "b" / "c" / "deep_file.json").exists()


# ---------------------------------------------------------------------------
# copy_destination_bootstrap
# ---------------------------------------------------------------------------


def test_copy_destination_bootstrap_creates_context_dir(tmp_path, capsys):
    """Creates .agent/context/ directory."""
    project_agent = tmp_path / ".agent"
    project_agent.mkdir(parents=True)

    copy_destination_bootstrap(project_agent)
    assert (project_agent / "context").exists()
    assert (project_agent / "context").is_dir()


def test_copy_destination_bootstrap_creates_config(tmp_path, capsys):
    """Creates destination_context.json with defaults."""
    project_agent = tmp_path / ".agent"
    project_agent.mkdir(parents=True)

    copy_destination_bootstrap(project_agent)
    config_file = project_agent / "config" / "destination_context.json"
    assert config_file.exists()
    import json

    data = json.loads(config_file.read_text(encoding="utf-8"))
    assert data["version"] == "1"
    assert data["max_bytes"] == 204800


def test_copy_destination_bootstrap_does_not_overwrite(tmp_path, capsys):
    """Existing destination_context.json is not overwritten."""
    project_agent = tmp_path / ".agent"
    config_dir = project_agent / "config"
    config_dir.mkdir(parents=True)
    existing = {"version": "2", "max_bytes": 99999, "custom": True}
    (config_dir / "destination_context.json").write_text(
        json.dumps(existing), encoding="utf-8"
    )

    copy_destination_bootstrap(project_agent)
    data = json.loads(
        (config_dir / "destination_context.json").read_text(encoding="utf-8")
    )
    assert data["custom"] is True
    assert data["max_bytes"] == 99999


def test_copy_destination_bootstrap_dry_run(tmp_path, capsys):
    """Dry-run does not create files."""
    project_agent = tmp_path / ".agent"
    project_agent.mkdir(parents=True)

    copy_destination_bootstrap(project_agent, dry_run=True)
    assert not (project_agent / "context").exists()
    assert not (project_agent / "config" / "destination_context.json").exists()
    out = capsys.readouterr().out
    assert "DRY-RUN" in out


def test_copy_destination_bootstrap_idempotent(tmp_path, capsys):
    """Second call does not change anything."""
    project_agent = tmp_path / ".agent"
    project_agent.mkdir(parents=True)

    copy_destination_bootstrap(project_agent)
    config_file = project_agent / "config" / "destination_context.json"
    content_first = config_file.read_text(encoding="utf-8")

    copy_destination_bootstrap(project_agent)
    content_second = config_file.read_text(encoding="utf-8")
    assert content_first == content_second


# WOT-2026-148a: copy_destination_bootstrap refuses a dangling link in config/

_CONFIG_CTX_REL = Path("config/destination_context.json")


def test_148a_copy_destination_bootstrap_refuses_dangling_link(tmp_path):
    """(a) .agent/config/destination_context.json itself is a dangling symlink ->
    the write must be refused. Before the fix copy2/write_text followed it and
    created the file outside .agent/."""
    project_agent = tmp_path / ".agent"
    project_agent.mkdir(parents=True)
    (project_agent / "config").mkdir()
    outside = tmp_path / "outside_ctx"
    outside.mkdir()
    link = project_agent / "config" / "destination_context.json"
    _make_file_link_140a(link, outside / "keep.txt")
    before = _tree_140a(outside)

    with pytest.raises(OSError, match="symlink o junction"):
        copy_destination_bootstrap(project_agent)

    assert _tree_140a(outside) == before


# ---------------------------------------------------------------------------
# INSTALLER_BOOTSTRAP_PATHS - residue survival
# ---------------------------------------------------------------------------


def test_destination_context_json_survives_residue_detection(tmp_path):
    """config/destination_context.json must not be pruned by detect_destination_residues."""
    source_agent = _create_minimal_agent_dir(tmp_path / "source")
    dest_agent = _create_minimal_agent_dir(tmp_path / "dest")
    # Add the bootstrap file to dest (simulating first install)
    config_dir = dest_agent / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "destination_context.json").write_text(
        '{"version": "1"}', encoding="utf-8"
    )

    residues = detect_destination_residues(source_agent, dest_agent)
    residue_names = {r.as_posix() for r in residues}
    assert "config/destination_context.json" not in residue_names, (
        f"destination_context.json should be excluded by INSTALLER_BOOTSTRAP_PATHS, "
        f"got residues: {residue_names}"
    )


# ---------------------------------------------------------------------------
# copy_gitleaks_config (WOT-2026-004b): portable seed, no-clobber
# ---------------------------------------------------------------------------


def _make_gitleaks_template(
    template_root: Path, body: str = "title = 'seed'\n"
) -> Path:
    src = template_root / "agent_system" / "templates" / "gitleaks.config.toml"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(body, encoding="utf-8")
    return src


def test_copy_gitleaks_config_creates_when_absent(tmp_path):
    template_root = tmp_path / "motor"
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    _make_gitleaks_template(template_root, "title = 'seed'\n")

    result = copy_gitleaks_config(template_root, dest_root, dry_run=False)

    dest = dest_root / ".gitleaks.toml"
    assert result is True
    assert dest.exists()
    assert dest.read_text(encoding="utf-8") == "title = 'seed'\n"


def test_copy_gitleaks_config_no_clobber_when_present(tmp_path):
    template_root = tmp_path / "motor"
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    _make_gitleaks_template(template_root, "title = 'seed'\n")

    custom = dest_root / ".gitleaks.toml"
    custom.write_text("title = 'destino custom'\n", encoding="utf-8")

    result = copy_gitleaks_config(template_root, dest_root, dry_run=False)

    # No-clobber: existing destino config preserved verbatim.
    assert result is True
    assert custom.read_text(encoding="utf-8") == "title = 'destino custom'\n"


def test_copy_gitleaks_config_missing_template_returns_false(tmp_path):
    template_root = tmp_path / "motor"
    (template_root / "agent_system" / "templates").mkdir(parents=True)
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    result = copy_gitleaks_config(template_root, dest_root, dry_run=False)

    assert result is False
    assert not (dest_root / ".gitleaks.toml").exists()


def test_copy_gitleaks_config_dry_run_does_not_write(tmp_path):
    template_root = tmp_path / "motor"
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    _make_gitleaks_template(template_root)

    result = copy_gitleaks_config(template_root, dest_root, dry_run=True)

    assert result is True
    assert not (dest_root / ".gitleaks.toml").exists()


# ---------------------------------------------------------------------------
# copy_gitleaks_config divergence WARN (WOT-2026-039k): the no-clobber opened a
# cascade gap -- seed additions never reached an already-provisioned destino.
# The installer now DETECTS and NAMES the absent seed sections without merging.
# ---------------------------------------------------------------------------

_SEED_TWO_BLOCKS = """\
title = "seed"
[extend]
useDefault = true

[[allowlists]]
description = "structural log paths"
paths = [
  '''(^|/)execution_log\\.md$''',
]

[[allowlists]]
description = "027n privacy_preflight fixtures"
regexes = [
  '''sk-live-abc12345''',
  '''A1b2C3d4E5f6G7h8''',
]
"""

_DEST_MISSING_027N = """\
title = "destino custom"
[extend]
useDefault = true

[[allowlists]]
description = "structural log paths"
paths = [
  '''(^|/)execution_log\\.md$''',
]
"""


def test_copy_gitleaks_config_warns_and_names_missing_section(tmp_path, capsys):
    """A pre-existing destino config missing a seed section gets a NAMED WARN,
    and the no-clobber keeps the destino file verbatim (no merge)."""
    template_root = tmp_path / "motor"
    _make_gitleaks_template(template_root, _SEED_TWO_BLOCKS)
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    config = dest_root / ".gitleaks.toml"
    config.write_text(_DEST_MISSING_027N, encoding="utf-8")
    before = config.read_text(encoding="utf-8")

    result = copy_gitleaks_config(template_root, dest_root, dry_run=False)

    out = capsys.readouterr().out
    assert result is True
    assert "[WARN]" in out
    assert "027n privacy_preflight fixtures" in out
    # The local section is preserved: the destino file is untouched.
    assert config.read_text(encoding="utf-8") == before


def test_copy_gitleaks_config_silent_when_destino_carries_all_sections(
    tmp_path, capsys
):
    """A destino that already carries every seed section (plus its own local
    block) produces NO warning: the local section never triggers a false hit."""
    template_root = tmp_path / "motor"
    _make_gitleaks_template(template_root, _SEED_TWO_BLOCKS)
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    (dest_root / ".gitleaks.toml").write_text(
        _SEED_TWO_BLOCKS + "\n[[allowlists]]\n"
        'description = "LOCAL destino block"\n'
        "regexes = [\n  '''sk_live_1234567890''',\n]\n",
        encoding="utf-8",
    )

    copy_gitleaks_config(template_root, dest_root, dry_run=False)

    out = capsys.readouterr().out
    assert "[WARN]" not in out


# WOT-2026-148a: copy_gitleaks_config refuses a dangling link at root level


def test_148a_copy_gitleaks_config_refuses_dangling_link(tmp_path):
    """(b) destination_root/.gitleaks.toml itself is a dangling symlink ->
    the copy2 must be refused before writing outside. Before the fix copy2
    followed it and wrote the seed to the external target."""
    template_root = tmp_path / "motor"
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    _make_gitleaks_template(template_root, "title = 'seed'\n")
    outside = tmp_path / "outside_gl"
    outside.mkdir()
    link = dest_root / ".gitleaks.toml"
    _make_file_link_140a(link, outside / "keep.txt")
    before = _tree_140a(outside)

    with pytest.raises(OSError, match="symlink o junction"):
        copy_gitleaks_config(template_root, dest_root, dry_run=False)

    assert _tree_140a(outside) == before


# ---------------------------------------------------------------------------
# propagate_claude_guard_hook (WOT-2026-071d): propagate the guard_paths
# write guard into a destino's tracked .claude/settings.json via a
# STRUCTURAL merge (never a clobber), atomic write, idempotent on re-sync.
# ---------------------------------------------------------------------------


def _canonical_command() -> str:
    import sys as _sys
    from pathlib import Path as _Path

    agent_hooks_dir = str(
        _Path(ias.__file__).resolve().parent.parent / ".agent" / "hooks"
    )
    if agent_hooks_dir not in _sys.path:
        _sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    return claude_guard_entry.canonical_hook_command()


def test_propagate_claude_guard_hook_creates_when_absent(tmp_path):
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    result = ias.propagate_claude_guard_hook(dest_root, dry_run=False)

    settings_path = dest_root / ".claude" / "settings.json"
    assert result is True
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    gating = settings["hooks"]["PreToolUse"]
    assert len(gating) == 1
    assert gating[0]["matcher"] == "Write|Edit|MultiEdit"
    assert gating[0]["hooks"][0]["command"] == _canonical_command()


def test_propagate_claude_guard_hook_preserves_unrelated_hooks(tmp_path):
    """MERGE, not clobber: unrelated hooks/keys in an existing settings.json
    survive the propagation untouched."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    existing = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "SomeOtherTool",
                    "hooks": [{"type": "command", "command": "echo hi"}],
                }
            ],
            "Stop": [
                {"matcher": "", "hooks": [{"type": "command", "command": "echo bye"}]}
            ],
        },
        "permissions": {"allow": ["Bash(ls)"]},
    }
    (claude_dir / "settings.json").write_text(json.dumps(existing, indent=2))

    ias.propagate_claude_guard_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["hooks"]["Stop"] == existing["hooks"]["Stop"]
    assert settings["permissions"] == existing["permissions"]
    pretooluse = settings["hooks"]["PreToolUse"]
    assert len(pretooluse) == 2
    assert any(e["matcher"] == "SomeOtherTool" for e in pretooluse)
    gating = [e for e in pretooluse if e["matcher"] == "Write|Edit|MultiEdit"]
    assert len(gating) == 1
    assert gating[0]["hooks"][0]["command"] == _canonical_command()


def test_propagate_claude_guard_hook_replaces_stale_command(tmp_path):
    """MUTATION target: a destino whose guard command drifted from canonical
    (e.g. an old bootstrap literal, or hand-edited) must be corrected, not
    left stale."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    stale = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [{"type": "command", "command": "echo STALE_COMMAND"}],
                }
            ]
        }
    }
    (claude_dir / "settings.json").write_text(json.dumps(stale, indent=2))

    ias.propagate_claude_guard_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    gating = settings["hooks"]["PreToolUse"]
    assert len(gating) == 1
    assert gating[0]["hooks"][0]["command"] == _canonical_command()
    assert gating[0]["hooks"][0]["command"] != "echo STALE_COMMAND"


def test_propagate_claude_guard_hook_idempotent_on_resync(tmp_path):
    """Re-running on an already-wired destino is a byte-identical no-op."""
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    ias.propagate_claude_guard_hook(dest_root, dry_run=False)
    settings_path = dest_root / ".claude" / "settings.json"
    before = settings_path.read_text(encoding="utf-8")

    result = ias.propagate_claude_guard_hook(dest_root, dry_run=False)

    after = settings_path.read_text(encoding="utf-8")
    assert result is True
    assert after == before


def test_propagate_claude_guard_hook_dry_run_does_not_write(tmp_path):
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    result = ias.propagate_claude_guard_hook(dest_root, dry_run=True)

    assert result is True
    assert not (dest_root / ".claude" / "settings.json").exists()


def test_propagate_claude_guard_hook_rejects_invalid_json(tmp_path):
    """Fail-safe: never overwrite a settings.json it cannot parse."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text("{not valid json", encoding="utf-8")

    result = ias.propagate_claude_guard_hook(dest_root, dry_run=False)

    assert result is False
    assert settings_path.read_text(encoding="utf-8") == "{not valid json"


def test_propagate_claude_guard_hook_fixes_all_duplicate_gating_entries(tmp_path):
    """A malformed settings.json with TWO gating entries, neither canonical,
    gets BOTH fixed -- never leaves a stale duplicate beside the correct one."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    malformed = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [{"type": "command", "command": "echo FIRST_STALE"}],
                },
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [{"type": "command", "command": "echo SECOND_STALE"}],
                },
            ]
        }
    }
    (claude_dir / "settings.json").write_text(json.dumps(malformed, indent=2))

    ias.propagate_claude_guard_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    gating = settings["hooks"]["PreToolUse"]
    assert len(gating) == 2
    for entry in gating:
        assert entry["hooks"][0]["command"] == _canonical_command()


# ---------------------------------------------------------------------------
# propagate_session_start_hook (Fase 0, M4/M5 integration 2026-10-15):
# sibling of propagate_claude_guard_hook -- same structural-merge, atomic,
# idempotent contract, for the SessionStart hook instead of PreToolUse.
# ---------------------------------------------------------------------------


def _canonical_session_start_command() -> str:
    import sys as _sys
    from pathlib import Path as _Path

    agent_hooks_dir = str(
        _Path(ias.__file__).resolve().parent.parent / ".agent" / "hooks"
    )
    if agent_hooks_dir not in _sys.path:
        _sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    return claude_guard_entry.canonical_session_start_command()


def _canonical_context_command(script: str, parent: str = "agent_hooks") -> str:
    """Return the unmodified generator output accepted by the portability gate."""
    import sys as _sys
    from pathlib import Path as _Path

    agent_hooks_dir = str(
        _Path(ias.__file__).resolve().parent.parent / ".agent" / "hooks"
    )
    if agent_hooks_dir not in _sys.path:
        _sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    return claude_guard_entry.canonical_command_for(script, parent)


def test_propagate_managed_claude_hooks_replaces_only_enumerated_legacy_commands(
    tmp_path,
):
    """155a: exact known legacy tokens are migrated in every managed event.

    A destination-owned command containing ``guard_paths`` as a substring is a
    negative control: it is not a motor command and must survive unchanged.
    """
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    legacy = {
        ("PreToolUse", "Write|Edit|MultiEdit"): "python .agent/hooks/guard_paths.py",
        ("PreCompact", ""): "python .agent/hooks/pre_compact_hook.py",
        ("PostToolUse", "Read|Grep|Glob|WebFetch"): (
            "python .agent/hooks/native_post_tool_hook.py"
        ),
        ("PostToolUse", "Write|Edit|MultiEdit"): (
            "python scripts/encoding_post_write_hook.py"
        ),
        ("Stop", ""): "python .agent/hooks/native_stop_hook.py",
        ("SubagentStop", ""): "python .agent/hooks/subagent_stop_hook.py",
        ("SessionStart", ""): "python .agent/hooks/session_start_hook.py",
    }
    hooks: dict[str, list[dict]] = {}
    for (event, matcher), command in legacy.items():
        hooks.setdefault(event, []).append(
            {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
        )
    hooks["PreToolUse"].append(
        {
            "matcher": "DestinationOwnTool",
            "hooks": [{"type": "command", "command": "echo guard_paths keep"}],
        }
    )
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(json.dumps({"hooks": hooks}, indent=2), encoding="utf-8")

    assert ias.propagate_managed_claude_hooks(dest_root) is True

    result = json.loads(settings_path.read_text(encoding="utf-8"))
    expected = {
        ("PreToolUse", "Write|Edit|MultiEdit"): _canonical_command(),
        ("PreCompact", ""): _canonical_context_command("pre_compact_hook.py"),
        ("PostToolUse", "Read|Grep|Glob|WebFetch"): _canonical_context_command(
            "native_post_tool_hook.py"
        ),
        ("PostToolUse", "Write|Edit|MultiEdit"): _canonical_context_command(
            "encoding_post_write_hook.py", "scripts"
        ),
        ("Stop", ""): _canonical_context_command("native_stop_hook.py"),
        ("SubagentStop", ""): _canonical_context_command("subagent_stop_hook.py"),
        ("SessionStart", ""): _canonical_session_start_command(),
    }
    for (event, matcher), command in expected.items():
        entry = next(
            item for item in result["hooks"][event] if item["matcher"] == matcher
        )
        assert entry["hooks"] == [{"type": "command", "command": command}]
    own = next(
        item
        for item in result["hooks"]["PreToolUse"]
        if item["matcher"] == "DestinationOwnTool"
    )
    assert own["hooks"] == [{"type": "command", "command": "echo guard_paths keep"}]
    first_bytes = settings_path.read_bytes()
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert settings_path.read_bytes() == first_bytes


def test_155a_managed_hook_propagation_reads_bom_and_rewrites_utf8(tmp_path):
    """BOM is accepted only on input; the established writer emits plain UTF-8."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"hooks": {}}).encode())

    assert ias.propagate_managed_claude_hooks(dest_root) is True

    raw = settings_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert json.loads(raw.decode("utf-8"))["hooks"]["SessionStart"]
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert settings_path.read_bytes() == raw


def test_155a_managed_hook_dry_run_is_read_only_and_reports_plan(tmp_path, capsys):
    """Dry-run reports the normalization action without changing settings bytes."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Write|Edit|MultiEdit",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python .agent/hooks/guard_paths.py",
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    assert ias.propagate_managed_claude_hooks(dest_root, dry_run=True) is True
    assert settings_path.read_bytes() == before
    assert "Would update" in capsys.readouterr().out


@pytest.mark.parametrize("payload", [{}, {"hooks": {}}])
def test_155a_managed_hook_empty_settings_shapes_are_completed(tmp_path, payload):
    """Empty settings and settings without hooks receive the managed defaults."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps(payload), encoding="utf-8")
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["hooks"]["PreToolUse"]


def test_155a_managed_hook_propagation_creates_complete_settings_when_absent(tmp_path):
    """An absent settings file becomes a complete canonical portable settings file."""
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    assert ias.propagate_managed_claude_hooks(dest_root) is True

    settings = json.loads(
        (dest_root / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    for event, matcher in ias._LEGACY_MOTOR_HOOK_COMMANDS:
        assert any(
            entry.get("matcher", "") == matcher for entry in settings["hooks"][event]
        )


def test_155a_mixed_managed_hooks_deduplicate_per_matcher_and_preserve_own_hook(
    tmp_path,
    capsys,
):
    """Mixed fleet state gets one canonical per matcher; own commands survive."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    canonical = _canonical_command()
    legacy = "python .agent/hooks/guard_paths.py"
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Write|Edit|MultiEdit",
                            "hooks": [
                                {"type": "command", "command": legacy},
                                {"type": "command", "command": canonical},
                                {"type": "command", "command": legacy},
                            ],
                        },
                        {
                            "matcher": "Write|Edit|MultiEdit",
                            "hooks": [{"type": "command", "command": legacy}],
                        },
                        {
                            "matcher": "Edit|Write|MultiEdit",
                            "hooks": [{"type": "command", "command": legacy}],
                        },
                        {
                            "matcher": "Write|Edit|MultiEdit",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": f"echo prefix {legacy} suffix",
                                }
                            ],
                        },
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    entries = settings["hooks"]["PreToolUse"]
    exact = [e for e in entries if e["matcher"] == "Write|Edit|MultiEdit"]
    alternate = [e for e in entries if e["matcher"] == "Edit|Write|MultiEdit"]
    assert sum(h.get("command") == canonical for e in exact for h in e["hooks"]) == 1
    assert (
        sum(h.get("command") == canonical for e in alternate for h in e["hooks"]) == 1
    )
    assert any(
        h.get("command") == f"echo prefix {legacy} suffix"
        for e in exact
        for h in e["hooks"]
    )
    assert "hook propio en entrada gating" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("matcher", "migrates"),
    [
        ("Edit|Write|MultiEdit", True),
        ("Write | Edit | MultiEdit", True),
        ("write|edit|multiedit", False),
    ],
)
def test_155a_migration_uses_portability_gate_matcher_predicate(
    tmp_path, matcher, migrates
):
    """Matcher order/spacing follows the gate; case-sensitive negatives stay put."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    legacy = "python .agent/hooks/guard_paths.py"
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": matcher,
                            "hooks": [{"type": "command", "command": legacy}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    entries = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"][
        "PreToolUse"
    ]
    target = next(entry for entry in entries if entry["matcher"] == matcher)
    commands = [hook.get("command") for hook in target["hooks"]]
    assert (_canonical_command() in commands) is migrates
    if not migrates:
        assert legacy in commands


@pytest.mark.parametrize(
    "rows",
    [
        [["legacy"]],
        [["canonical"]],
        [["canonical", "own"]],
        [["legacy", "canonical"]],
        [["legacy", "own"]],
        [["legacy"], ["canonical", "own"]],
        [["canonical"], ["canonical"]],
        [["legacy"], ["legacy"], ["canonical", "own"]],
        [["legacy"], []],
    ],
)
def test_155a_managed_migration_is_deterministic_and_gate_visible(
    tmp_path, rows, capsys
):
    """Every mixed shape normalizes to one canonical and a byte-level fixed point."""
    import scripts.check_claude_settings_portability as portability

    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    canonical = _canonical_command()
    legacy = "python .agent/hooks/guard_paths.py"
    own = "echo own"
    hooks_by_name = {
        "legacy": {"type": "command", "command": legacy},
        "canonical": {"type": "command", "command": canonical},
        "own": {"type": "command", "command": own},
    }
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Write|Edit|MultiEdit",
                            "hooks": [hooks_by_name[name] for name in row],
                        }
                        for row in rows
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    first_bytes = settings_path.read_bytes()
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert settings_path.read_bytes() == first_bytes
    settings = json.loads(first_bytes)
    gating = [
        entry
        for entry in settings["hooks"]["PreToolUse"]
        if any(
            tok in entry.get("matcher", "") for tok in ("Write", "Edit", "MultiEdit")
        )
    ]
    assert (
        sum(
            hook.get("command") == canonical
            for entry in gating
            for hook in entry["hooks"]
        )
        == 1
    )
    assert all(
        entry.get("hooks") or set(entry) - {"matcher", "hooks"}
        for entry in settings["hooks"]["PreToolUse"]
    )
    assert any(
        hook.get("command") == own
        for entry in settings["hooks"]["PreToolUse"]
        for hook in entry["hooks"]
    ) == ("own" in {name for row in rows for name in row})
    violations = portability.check_settings_file(settings_path)
    has_own = "own" in {name for row in rows for name in row}
    assert bool(violations) is has_own
    if has_own:
        assert any("arbitrary commands" in violation for violation in violations)
        assert "hook propio en entrada gating" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("name", "entries", "owned"),
    [
        (
            "propio_exacto",
            [{"matcher": "Write|Edit|MultiEdit", "hooks": ["echo own"]}],
            ["echo own"],
        ),
        (
            "subcadena_legacy",
            [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": ["echo prefix python .agent/hooks/guard_paths.py suffix"],
                }
            ],
            ["echo prefix python .agent/hooks/guard_paths.py suffix"],
        ),
        (
            "subcadena_canonico",
            [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [f"echo prefix {_canonical_command()} suffix"],
                }
            ],
            [f"echo prefix {_canonical_command()} suffix"],
        ),
        (
            "dos_entradas_mismo_matcher",
            [
                {"matcher": "Write|Edit|MultiEdit", "hooks": ["echo first"]},
                {"matcher": "Write|Edit|MultiEdit", "hooks": ["echo second"]},
            ],
            ["echo first", "echo second"],
        ),
        (
            "matcher_alternativo",
            [{"matcher": "DestinationOwnTool", "hooks": ["echo own"]}],
            ["echo own"],
        ),
    ],
)
def test_155a_managed_hook_fixed_point_normalizes_each_ownership_shape(
    tmp_path, name, entries, owned
):
    """One pass reaches the same event/matcher normal form as every later pass."""
    dest_root = tmp_path / name
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": entry["matcher"],
                            "hooks": [
                                {"type": "command", "command": command}
                                for command in entry["hooks"]
                            ],
                        }
                        for entry in entries
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    first = settings_path.read_bytes()
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert settings_path.read_bytes() == first
    settings = json.loads(first)
    commands = [
        hook["command"]
        for entry in settings["hooks"]["PreToolUse"]
        for hook in entry["hooks"]
    ]
    assert commands.count(_canonical_command()) == 1
    for command in owned:
        assert command in commands
    if name == "matcher_alternativo":
        own_entry = next(
            entry
            for entry in settings["hooks"]["PreToolUse"]
            if entry["matcher"] == "DestinationOwnTool"
        )
        assert own_entry["hooks"] == [{"type": "command", "command": "echo own"}]


def test_155a_managed_hook_product_shapes_reach_a_lossless_fixed_point(tmp_path):
    """Cartesian entry forms prove no own command is duplicated or lost on re-sync."""
    canonical = _canonical_command()
    legacy = "python .agent/hooks/guard_paths.py"
    contents = {
        "legacy": legacy,
        "canonical": canonical,
        "own": "echo own",
        "own_substring": f"echo prefix {legacy} suffix",
    }
    forms = ("simple", "metadata", "empty", "without_commands")
    case_number = 0
    for count in range(1, 4):
        for position in range(count):
            for form, content_name in itertools.product(forms, contents):
                case_number += 1
                entries = [
                    {
                        "matcher": "Write|Edit|MultiEdit",
                        "hooks": [{"type": "command", "command": legacy}],
                    }
                    for _ in range(count)
                ]
                target = entries[position]
                if form == "without_commands":
                    target.pop("hooks")
                else:
                    target["hooks"] = (
                        []
                        if form == "empty"
                        else [{"type": "command", "command": contents[content_name]}]
                    )
                if form == "metadata":
                    target.update({"timeout": 10, "statusMessage": "own"})
                dest_root = tmp_path / f"case-{case_number}"
                settings_path = dest_root / ".claude" / "settings.json"
                settings_path.parent.mkdir(parents=True)
                settings_path.write_text(
                    json.dumps({"hooks": {"PreToolUse": entries}}), encoding="utf-8"
                )
                expected_own = sorted(
                    hook["command"]
                    for entry in entries
                    for hook in entry.get("hooks", [])
                    if hook["command"] not in {legacy, canonical}
                )

                assert ias.propagate_managed_claude_hooks(dest_root) is True
                first = settings_path.read_bytes()
                assert ias.propagate_managed_claude_hooks(dest_root) is True
                assert settings_path.read_bytes() == first
                normalized = json.loads(first)["hooks"]["PreToolUse"]
                commands = [
                    hook["command"] for entry in normalized for hook in entry["hooks"]
                ]
                actual_own = sorted(
                    command
                    for command in commands
                    if command not in {legacy, canonical}
                )
                assert actual_own == expected_own
                assert commands.count(canonical) == 1


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"hooks": {}},
        {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "DestinationOwnTool",
                        "hooks": [{"type": "command", "command": "echo own"}],
                    }
                ]
            }
        },
    ],
)
def test_155a_managed_hook_missing_events_create_canonical_fixed_point(
    tmp_path, settings
):
    """Empty groups create their canonical entry on pass one, never index group[0]."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps(settings), encoding="utf-8")

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    first = settings_path.read_bytes()
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert settings_path.read_bytes() == first
    actual = json.loads(first)
    for event, matcher in ias._LEGACY_MOTOR_HOOK_COMMANDS:
        assert any(
            entry.get("matcher", "") == matcher for entry in actual["hooks"][event]
        )
    if settings.get("hooks", {}).get("PreToolUse"):
        own = next(
            entry
            for entry in actual["hooks"]["PreToolUse"]
            if entry["matcher"] == "DestinationOwnTool"
        )
        assert own["hooks"] == [{"type": "command", "command": "echo own"}]


def test_155a_missing_hooks_key_is_a_safe_empty_hook_list(tmp_path):
    """A gate-tolerated missing hooks key never raises and receives the canonical guard."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit"}]}}),
        encoding="utf-8",
    )

    assert ias._settings_preflight_problem(dest_root) is None
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["hooks"]["PreToolUse"][0]["hooks"] == [
        {"type": "command", "command": _canonical_command()}
    ]


def test_155a_alternate_gating_matcher_gets_canonical_entry_and_warning(
    tmp_path, capsys
):
    """An owned Write-only matcher survives while a full canonical guard is added."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Write",
                            "hooks": [{"type": "command", "command": "echo own"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    entries = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"][
        "PreToolUse"
    ]
    assert any(
        entry["matcher"] == "Write|Edit|MultiEdit"
        and entry["hooks"] == [{"type": "command", "command": _canonical_command()}]
        for entry in entries
    )
    out = capsys.readouterr().out
    assert "matcher gating alternativo" in out
    # The WARN must not promise coverage: the gate stays red while the owned
    # hook remains in a gating matcher.
    assert "gate seguira rojo" in out
    assert "gate tenga cobertura" not in out


def test_155a_non_gating_events_may_omit_matcher_when_gate_accepts_them(tmp_path):
    """P8 does not block canonical PreCompact or SessionStart entries lacking matcher."""
    commands = ias._managed_hook_commands()
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreCompact": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": commands[("PreCompact", "")],
                                }
                            ]
                        }
                    ],
                    "SessionStart": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": commands[("SessionStart", "")],
                                }
                            ]
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias._settings_preflight_problem(dest_root) is None
    assert ias.propagate_managed_claude_hooks(dest_root) is True


def test_155a_non_gating_owned_alternate_warns_but_canonical_control_does_not(
    tmp_path, capsys
):
    """Unknown non-gating ownership is visible instead of a silent false green."""
    commands = ias._managed_hook_commands()
    dest_root = tmp_path / "owned"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "DestinationOwnTool",
                            "hooks": [{"type": "command", "command": "echo own"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert "evento no gestionado" in capsys.readouterr().out

    control_root = tmp_path / "control"
    control_path = control_root / ".claude" / "settings.json"
    control_path.parent.mkdir(parents=True)
    control_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "",
                            "hooks": [
                                {"type": "command", "command": commands[("Stop", "")]}
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    assert ias.propagate_managed_claude_hooks(control_root) is True
    assert "evento no gestionado" not in capsys.readouterr().out


def test_155a_gate_empty_implies_p8_clean_and_a_red_sync_is_explained(tmp_path, capsys):
    """Invariant: gate-empty is never blocked by P8; a red sync always warns."""
    from scripts import check_claude_settings_portability as gate

    managed = ias._managed_hook_commands()
    canonical_events: dict[str, list[dict]] = {}
    for (event, matcher), command in managed.items():
        entry: dict = {}
        if event not in {"PreCompact", "SessionStart"}:
            entry["matcher"] = matcher
        entry["hooks"] = [{"type": "command", "command": command}]
        canonical_events.setdefault(event, []).append(entry)

    cases = [
        ({"hooks": canonical_events}, None),
        ({"hooks": {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit"}]}}, None),
        (
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Write",
                            "hooks": [{"type": "command", "command": "echo own"}],
                        }
                    ]
                }
            },
            "matcher gating alternativo",
        ),
        ({"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": []}]}}, None),
        ({"hooks": {}}, None),
    ]
    for index, (settings, expected_warn) in enumerate(cases):
        dest = tmp_path / f"invariant-{index}"
        path = dest / ".claude" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(settings), encoding="utf-8")

        accepted_before = gate.check_settings_file(path)
        if not accepted_before:
            assert ias._settings_preflight_problem(dest) is None

        capsys.readouterr()
        assert ias.propagate_managed_claude_hooks(dest) is True
        out = capsys.readouterr().out
        remaining = gate.check_settings_file(path)
        assert not remaining or "[WARN]" in out, (index, remaining, out)
        if expected_warn is not None:
            assert expected_warn in out, (index, out)


def test_155a_pre_058a_session_start_literal_is_migrated(tmp_path):
    """The fail-closed SessionStart command a real destino carries is migrated."""
    legacy = ias._pre_058a_session_start_command()
    assert "hook failed (fail-closed)" in legacy
    # Drift pin: this is the historic literal installers wrote before WOT-2026-058a.
    assert hashlib.sha256(legacy.encode("utf-8")).hexdigest()[:12] == "e3b84ceebb3c"
    assert legacy in ias._LEGACY_MOTOR_HOOK_COMMANDS[("SessionStart", "")]
    canonical = ias._managed_hook_commands()[("SessionStart", "")]
    assert canonical != legacy
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "",
                            "hooks": [{"type": "command", "command": legacy}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    first = settings_path.read_bytes()
    settings = json.loads(first)
    commands = [
        hook["command"]
        for entry in settings["hooks"]["SessionStart"]
        for hook in entry["hooks"]
    ]
    assert commands == [canonical]

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert settings_path.read_bytes() == first


@pytest.mark.parametrize("command", [7, None, [], "\ud800"])
def test_155a_unwritable_hook_command_fails_closed_without_sync_tmp(tmp_path, command):
    """P8 and propagate reject non-string/lone-surrogate commands; no temp leaks."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "",
                            "hooks": [{"type": "command", "command": command}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    problem = ias._settings_preflight_problem(dest_root)
    assert problem is not None and "P8" in problem
    assert ias.propagate_managed_claude_hooks(dest_root) is False
    assert settings_path.read_bytes() == before
    assert not list(settings_path.parent.glob("*.sync-tmp"))


def test_155a_owned_hook_census_warns_once_per_entry(tmp_path, capsys):
    """One WARN per owned entry, including events outside the managed set."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "Notification": [
                        {
                            "matcher": "",
                            "hooks": [{"type": "command", "command": "echo notify"}],
                        }
                    ],
                    "PostToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "echo post"}],
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    out = capsys.readouterr().out
    assert out.count("[WARN] hook en evento no gestionado (censo)") == 2
    assert "evento=Notification" in out
    assert "evento=PostToolUse" in out


def test_155a_warn_rendering_and_write_stay_fail_closed_on_non_ascii(tmp_path, capsys):
    """A lone surrogate in a non-command hook cannot crash the WARN or leak a tmp."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "Notification": [
                        {
                            "matcher": "",
                            "hooks": [{"type": "prompt", "command": "echo \ud800"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    assert ias.propagate_managed_claude_hooks(dest_root) is False
    out = capsys.readouterr().out
    assert "evento=Notification" in out
    out.encode("ascii")
    assert settings_path.read_bytes() == before
    assert not list(settings_path.parent.glob("*.sync-tmp"))


def test_155a_canonical_settings_hit_skip_without_rewriting(tmp_path, capsys):
    """An already canonical document takes SKIP and keeps its exact bytes."""
    managed = ias._managed_hook_commands()
    hooks: dict[str, list[dict]] = {}
    for (event, matcher), command in managed.items():
        hooks.setdefault(event, []).append(
            {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
        )
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    # Compact formatting differs from the writer's indent=2 output: a rewrite
    # would change the bytes, so this test bites the resurrected SKIP branch.
    settings_path.write_text(
        json.dumps({"hooks": hooks}, separators=(",", ":")), encoding="utf-8"
    )
    before = settings_path.read_bytes()

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    assert "[SKIP]" in capsys.readouterr().out
    assert settings_path.read_bytes() == before


def test_155a_warn_sanitizes_matcher_event_and_destination(tmp_path, capsys):
    """A surrogate in the matcher cannot crash the WARN on a cp1252 console."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "star\ud800tup",
                            "hooks": [{"type": "command", "command": "echo own"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    assert ias.propagate_managed_claude_hooks(dest_root) is False
    out = capsys.readouterr().out
    assert "evento=Stop" in out
    out.encode("ascii")
    assert not list(settings_path.parent.glob("*.sync-tmp"))


@pytest.mark.parametrize(
    ("event", "matcher"),
    [
        ("SessionStart", "startup"),
        ("Stop", "Task"),
        ("PostToolUse", "Bash"),
        ("PreToolUse", "Write"),
    ],
)
def test_155a_managed_command_under_unknown_matcher_is_never_mute(
    tmp_path, capsys, event, matcher
):
    """F1: sync green + gate red must always be explained by a WARN.

    PreToolUse is the negative control: the exact-matcher canonical entry is
    already present, so the partial matcher stays green and no WARN is due.
    """
    from scripts import check_claude_settings_portability as gate

    managed = ias._managed_hook_commands()
    hooks: dict[str, list[dict]] = {}
    for (managed_event, managed_matcher), command in managed.items():
        hooks.setdefault(managed_event, []).append(
            {
                "matcher": managed_matcher,
                "hooks": [{"type": "command", "command": command}],
            }
        )
    event_matcher = next(m for (e, m) in managed if e == event)
    hooks[event].append(
        {
            "matcher": matcher,
            "hooks": [{"type": "command", "command": managed[(event, event_matcher)]}],
        }
    )
    dest_root = tmp_path / f"case-{event}"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")

    before = gate.check_settings_file(settings_path)
    if event == "PreToolUse":
        assert before == []
    else:
        assert any("is not a known hook target" in message for message in before)
    capsys.readouterr()

    assert ias.propagate_managed_claude_hooks(dest_root) is True
    out = capsys.readouterr().out
    after = gate.check_settings_file(settings_path)
    if event == "PreToolUse":
        assert after == []
    else:
        assert any("is not a known hook target" in message for message in after)
        assert "[WARN]" in out
        assert f"evento={event}" in out


def test_155a_p10_rejects_relative_motor_root_with_self_service_message(tmp_path):
    """A relative motor_root has no verifiable base: P10 bites, override admits."""
    source = tmp_path / "motor"
    (source / ".agent").mkdir(parents=True)
    (source / ".agent" / "agent_controller.py").write_text("# stub\n")
    dest = tmp_path / "dest"
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)

    for base in (link.parent, dest):
        link.write_text(
            json.dumps({"motor_root": os.path.relpath(source, base)}),
            encoding="utf-8",
        )
        problem = ias._source_repoint_problem(source, dest, False)
        assert problem is not None and "relativo" in problem
        assert ias._source_repoint_problem(source, dest, True) is None

    link.write_text(json.dumps({"motor_root": str(source)}), encoding="utf-8")
    assert ias._source_repoint_problem(source, dest, False) is None


@pytest.mark.parametrize(
    "shape",
    [
        b"{ not json",
        b"[]",
        json.dumps({"hooks": []}).encode(),
        json.dumps({"hooks": {"PreToolUse": {}}}).encode(),
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": {}}]}}
        ).encode(),
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": ["x"]}]}}
        ).encode(),
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [7]}]}}
        ).encode(),
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [None]}]}}
        ).encode(),
        json.dumps({"hooks": {"PreToolUse": [{"matcher": 7, "hooks": []}]}}).encode(),
    ],
)
def test_155a_propagate_managed_hooks_rejects_each_malformed_settings_shape(
    tmp_path, shape
):
    """Managed-hook propagation fails closed for every malformed settings form."""
    dest_root = tmp_path / "dest"
    settings_path = dest_root / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_bytes(shape)
    before = settings_path.read_bytes()
    assert "P8" in (ias._settings_preflight_problem(dest_root) or "")
    assert ias.propagate_managed_claude_hooks(dest_root) is False
    assert settings_path.read_bytes() == before


def test_propagate_session_start_hook_creates_when_absent(tmp_path):
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    result = ias.propagate_session_start_hook(dest_root, dry_run=False)

    settings_path = dest_root / ".claude" / "settings.json"
    assert result is True
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    session_start = settings["hooks"]["SessionStart"]
    assert len(session_start) == 1
    assert session_start[0]["matcher"] == ""
    assert session_start[0]["hooks"][0]["command"] == _canonical_session_start_command()


def test_propagate_session_start_hook_preserves_unrelated_hooks(tmp_path):
    """MERGE, not clobber: unrelated hooks/keys in an existing settings.json
    survive the propagation untouched -- including the PreToolUse write
    guard, so re-running install doesn't silently drop it."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    existing = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [{"type": "command", "command": "echo guard"}],
                }
            ],
            "Stop": [
                {"matcher": "", "hooks": [{"type": "command", "command": "echo bye"}]}
            ],
        },
        "permissions": {"allow": ["Bash(ls)"]},
    }
    (claude_dir / "settings.json").write_text(json.dumps(existing, indent=2))

    ias.propagate_session_start_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["hooks"]["Stop"] == existing["hooks"]["Stop"]
    assert settings["hooks"]["PreToolUse"] == existing["hooks"]["PreToolUse"]
    assert settings["permissions"] == existing["permissions"]
    session_start = settings["hooks"]["SessionStart"]
    assert len(session_start) == 1
    assert session_start[0]["hooks"][0]["command"] == _canonical_session_start_command()


def test_propagate_session_start_hook_replaces_stale_command(tmp_path):
    """MUTATION target: a destino whose SessionStart command drifted from
    canonical must be corrected, not left stale."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    stale = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": "echo STALE_COMMAND"}],
                }
            ]
        }
    }
    (claude_dir / "settings.json").write_text(json.dumps(stale, indent=2))

    ias.propagate_session_start_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    session_start = settings["hooks"]["SessionStart"]
    assert len(session_start) == 1
    assert session_start[0]["hooks"][0]["command"] == _canonical_session_start_command()
    assert session_start[0]["hooks"][0]["command"] != "echo STALE_COMMAND"
    # The stale command must be REMOVED, not merely pushed behind the
    # canonical one -- Claude Code would otherwise still run it.
    assert len(session_start[0]["hooks"]) == 1


def test_propagate_session_start_hook_migrates_old_fail_closed_literal(tmp_path):
    """WOT-2026-058a Revisor finding (codex, P1): a destino installed
    BEFORE this ticket carries the OLD fail-closed generator's literal in
    its SessionStart entry. Re-sync must REPLACE it, never leave it
    sitting alongside the new fail-open command -- otherwise the stale
    rc=2 launcher still runs when the target is missing, defeating the
    whole point of this ticket.
    """
    import sys as _sys
    from pathlib import Path as _Path

    agent_hooks_dir = str(
        _Path(ias.__file__).resolve().parent.parent / ".agent" / "hooks"
    )
    if agent_hooks_dir not in _sys.path:
        _sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    old_fail_closed = claude_guard_entry.canonical_command_for(
        "session_start_hook.py", "agent_hooks"
    )
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    pre_ticket = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": old_fail_closed}],
                }
            ]
        }
    }
    (claude_dir / "settings.json").write_text(json.dumps(pre_ticket, indent=2))

    ias.propagate_session_start_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    session_start = settings["hooks"]["SessionStart"]
    assert len(session_start) == 1
    hooks = session_start[0]["hooks"]
    assert len(hooks) == 1, (
        "the old fail-closed literal must be REMOVED, not kept alongside "
        "the new fail-open one"
    )
    assert hooks[0]["command"] == _canonical_session_start_command()
    assert hooks[0]["command"] != old_fail_closed

    # Behavioral proof: launch the RESULTING command with the target
    # absent and confirm it degrades (rc=0), not the old rc=2.
    import shlex
    import subprocess

    code = shlex.split(hooks[0]["command"])[-1]
    result = subprocess.run(
        [_sys.executable, "-c", code],
        input=b"{}",
        cwd=str(dest_root),
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def test_propagate_session_start_hook_cleans_up_already_coexisting_stale(tmp_path):
    """WOT-2026-058a Revisor finding (codex, ronda 2, P1): a destino that
    was ALREADY re-synced once by the pre-fix (prepend-and-keep) logic
    carries BOTH the new canonical command and the old fail-closed one in
    the SAME entry's hooks list. The old already_wired check
    (`canonical_hook in entry.hooks`) returned True for this exact shape
    and SKIPPED cleanup forever -- a destino that hit this state once
    before the fix never self-heals on any later re-sync.
    """
    import sys as _sys
    from pathlib import Path as _Path

    agent_hooks_dir = str(
        _Path(ias.__file__).resolve().parent.parent / ".agent" / "hooks"
    )
    if agent_hooks_dir not in _sys.path:
        _sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    old_fail_closed = claude_guard_entry.canonical_command_for(
        "session_start_hook.py", "agent_hooks"
    )
    new_canonical = _canonical_session_start_command()
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    coexisting = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": new_canonical},
                        {"type": "command", "command": old_fail_closed},
                    ],
                }
            ]
        }
    }
    (claude_dir / "settings.json").write_text(json.dumps(coexisting, indent=2))

    ias.propagate_session_start_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    session_start = settings["hooks"]["SessionStart"]
    assert len(session_start) == 1
    hooks = session_start[0]["hooks"]
    assert hooks == [{"type": "command", "command": new_canonical}], (
        "the coexisting stale literal must be purged, not left alongside "
        "the canonical command just because the canonical one is PRESENT"
    )


def test_propagate_session_start_hook_cleans_up_old_plus_new_separate_entries(
    tmp_path: Path,
):
    """Sibling of the coexisting-in-one-entry case: the new command lives
    in its OWN entry, separate from an old entry that still carries only
    the stale fail-closed command. already_wired must not short-circuit
    here either.
    """
    import sys as _sys
    from pathlib import Path as _Path

    agent_hooks_dir = str(
        _Path(ias.__file__).resolve().parent.parent / ".agent" / "hooks"
    )
    if agent_hooks_dir not in _sys.path:
        _sys.path.insert(0, agent_hooks_dir)
    import claude_guard_entry

    old_fail_closed = claude_guard_entry.canonical_command_for(
        "session_start_hook.py", "agent_hooks"
    )
    new_canonical = _canonical_session_start_command()
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    separate_entries = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": new_canonical}],
                },
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": old_fail_closed}],
                },
            ]
        }
    }
    (claude_dir / "settings.json").write_text(json.dumps(separate_entries, indent=2))

    ias.propagate_session_start_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    session_start = settings["hooks"]["SessionStart"]
    for entry in session_start:
        assert entry["hooks"] == [{"type": "command", "command": new_canonical}], (
            "every SessionStart entry must end up canonical-only; an old "
            "sibling entry must not survive just because another entry "
            "already carries the new command"
        )


def test_propagate_session_start_hook_idempotent_on_resync(tmp_path):
    """Re-running on an already-wired destino is a byte-identical no-op."""
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    ias.propagate_session_start_hook(dest_root, dry_run=False)
    settings_path = dest_root / ".claude" / "settings.json"
    before = settings_path.read_text(encoding="utf-8")

    result = ias.propagate_session_start_hook(dest_root, dry_run=False)

    after = settings_path.read_text(encoding="utf-8")
    assert result is True
    assert after == before


def test_propagate_session_start_hook_dry_run_does_not_write(tmp_path):
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    result = ias.propagate_session_start_hook(dest_root, dry_run=True)

    assert result is True
    assert not (dest_root / ".claude" / "settings.json").exists()


def test_propagate_session_start_hook_rejects_invalid_json(tmp_path):
    """Fail-safe: never overwrite a settings.json it cannot parse."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text("{not valid json", encoding="utf-8")

    result = ias.propagate_session_start_hook(dest_root, dry_run=False)

    assert result is False
    assert settings_path.read_text(encoding="utf-8") == "{not valid json"


def test_propagate_session_start_hook_fixes_all_duplicate_gating_entries(tmp_path):
    """A malformed settings.json with TWO SessionStart entries, neither
    canonical, gets BOTH fixed -- never leaves a stale duplicate beside the
    correct one."""
    dest_root = tmp_path / "dest"
    claude_dir = dest_root / ".claude"
    claude_dir.mkdir(parents=True)
    malformed = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": "echo FIRST_STALE"}],
                },
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": "echo SECOND_STALE"}],
                },
            ]
        }
    }
    (claude_dir / "settings.json").write_text(json.dumps(malformed, indent=2))

    ias.propagate_session_start_hook(dest_root, dry_run=False)

    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    session_start = settings["hooks"]["SessionStart"]
    assert len(session_start) == 2
    for entry in session_start:
        assert entry["hooks"][0]["command"] == _canonical_session_start_command()
        assert len(entry["hooks"]) == 1, "stale literal left alongside canonical"


# ---------------------------------------------------------------------------
# ensure_destination_projections_ignored (WOT-2026-020t)
# ---------------------------------------------------------------------------


def test_destination_projections_adds_collaboration_for_destination(tmp_path):
    """WOT-2026-059f: a real destination (motor_root != project_root) gets the
    6 explicit collaboration files gitignored (not the blanket directory --
    STRATEGY_WOT-*.md/AUDIT_WOT-*.md are canonical artefacts excluded on
    purpose) alongside the shared projection entries."""
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    added = ensure_destination_projections_ignored(
        dest_root, dry_run=False, motor_root=motor_root
    )

    gitignore = (dest_root / ".gitignore").read_text(encoding="utf-8")
    expected_files = {
        ".agent/collaboration/work_plan.md",
        ".agent/collaboration/STATE.md",
        ".agent/collaboration/TURN.md",
        ".agent/collaboration/execution_log.md",
        ".agent/collaboration/notifications.md",
        ".agent/collaboration/review_queue.md",
    }
    assert expected_files.issubset(set(added))
    assert ".agent/collaboration/" not in added
    assert ".agent/config/motor_destination_link.json" in added
    for entry in expected_files:
        assert entry in gitignore
    assert ".agent/collaboration/\n" not in gitignore
    assert "# motor-managed: regenerable projections (WOT-2026-016p)" in gitignore


def test_destination_projections_skips_collaboration_for_motor(tmp_path):
    """The motor itself (motor_root == project_root) versions .agent/collaboration/;
    the guard is a no-op and must NOT touch its .gitignore."""
    motor_root = tmp_path / "motor"
    motor_root.mkdir()

    added = ensure_destination_projections_ignored(
        motor_root, dry_run=False, motor_root=motor_root
    )

    assert added == []
    assert not (motor_root / ".gitignore").exists()


def test_destination_projections_idempotent(tmp_path):
    """Running twice adds nothing the second time and leaves the file unchanged."""
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    ensure_destination_projections_ignored(
        dest_root, dry_run=False, motor_root=motor_root
    )
    first = (dest_root / ".gitignore").read_text(encoding="utf-8")

    added2 = ensure_destination_projections_ignored(
        dest_root, dry_run=False, motor_root=motor_root
    )
    second = (dest_root / ".gitignore").read_text(encoding="utf-8")

    assert added2 == []
    assert first == second


def test_destination_projections_dry_run_does_not_write(tmp_path):
    """Dry-run reports the missing entries but does not create .gitignore."""
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    added = ensure_destination_projections_ignored(
        dest_root, dry_run=True, motor_root=motor_root
    )

    assert ".agent/collaboration/work_plan.md" in added
    assert ".agent/collaboration/" not in added
    assert not (dest_root / ".gitignore").exists()


def test_destination_projections_no_motor_root_defaults_to_destination(tmp_path):
    """Without motor_root (backward-compat default) the call assumes a destination
    and gitignores collaboration."""
    dest_root = tmp_path / "dest"
    dest_root.mkdir()

    added = ensure_destination_projections_ignored(dest_root, dry_run=False)

    assert ".agent/collaboration/work_plan.md" in added
    assert ".agent/collaboration/" not in added
    text = (dest_root / ".gitignore").read_text(encoding="utf-8")
    assert ".agent/collaboration/work_plan.md" in text


def test_destination_projections_respects_existing_entries(tmp_path):
    """Entries already present (user's own or a prior managed block) are not
    duplicated; only missing ones are appended."""
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    (dest_root / ".gitignore").write_text(
        ".agent/collaboration/work_plan.md\n.agent/runtime/\n", encoding="utf-8"
    )

    added = ensure_destination_projections_ignored(
        dest_root, dry_run=False, motor_root=motor_root
    )

    assert ".agent/collaboration/work_plan.md" not in added
    assert ".agent/runtime/" not in added
    assert ".agent/collaboration/STATE.md" in added
    assert ".agent/config/motor_destination_link.json" in added
    text = (dest_root / ".gitignore").read_text(encoding="utf-8")
    assert text.count(".agent/collaboration/work_plan.md") == 1


# ---------------------------------------------------------------------------
# write_motor_destination_link: ticket_prefix preservation (WOT-2026-023i)
# ---------------------------------------------------------------------------


def _write_link(tmp_path: Path, prefix: str | None = None, **kwargs) -> Path:
    """Run write_motor_destination_link against a scratch destination and
    return the link file path."""
    motor_root = tmp_path / "motor"
    subprocess.run(
        ["git", "init", "--quiet", str(motor_root)],
        check=True,
        capture_output=True,
    )
    dest_root = tmp_path / "dest"
    dest_root.mkdir(exist_ok=True)
    project_agent = dest_root / ".agent"
    project_agent.mkdir(exist_ok=True)
    write_motor_destination_link(
        project_agent=project_agent,
        motor_root=motor_root,
        destination_root=dest_root,
        motor_version="v9.17.1",
        ticket_prefix=prefix,
        **kwargs,
    )
    return project_agent / "config" / "motor_destination_link.json"


def _init_git_repo(path: Path, *, bare: bool = False) -> Path:
    """Create a real Git checkout or bare repository for link-contract tests."""
    command = ["git", "init", "--quiet"]
    if bare:
        command.append("--bare")
    command.append(str(path))
    subprocess.run(command, check=True, capture_output=True)
    return path


def test_writer_adds_resolved_motor_checkout_for_non_bare_motor(tmp_path):
    """m-01: a real non-bare motor writes the exact checkout path in the link."""
    motor_root = _init_git_repo(tmp_path / "motor")
    destination_root = tmp_path / "destination"
    project_agent = destination_root / ".agent"
    project_agent.mkdir(parents=True)

    write_motor_destination_link(
        project_agent=project_agent,
        motor_root=motor_root,
        destination_root=destination_root,
        motor_version="v9.17.1",
    )

    payload = json.loads(
        (project_agent / "config" / "motor_destination_link.json").read_text(
            encoding="utf-8"
        )
    )
    assert payload["motor_checkout"] == str(motor_root.resolve())
    assert Path(payload["motor_checkout"]).is_dir()


def test_writer_rejects_bare_motor_with_actionable_typed_error(tmp_path):
    """m-02: the direct writer path rejects a bare motor before writing a link."""
    motor_root = _init_git_repo(tmp_path / "bare-motor", bare=True)
    destination_root = tmp_path / "destination"
    project_agent = destination_root / ".agent"
    project_agent.mkdir(parents=True)

    with pytest.raises(
        ias.MotorCheckoutError,
        match=r"checkout no bare.*install/sync desde un checkout no bare",
    ):
        write_motor_destination_link(
            project_agent=project_agent,
            motor_root=motor_root,
            destination_root=destination_root,
            motor_version="v9.17.1",
        )

    assert not (project_agent / "config" / "motor_destination_link.json").exists()


def test_writer_rejects_motor_checkout_when_git_executable_is_missing(
    tmp_path, monkeypatch
):
    """m-02: a missing git executable fails explicit, never a silent degrade.

    Scoped to ``ias._ensure_non_bare_motor_checkout`` only (not a global
    ``shutil.which`` block) so this test cannot mask git lookups done by
    unrelated production paths, the exact collision that moved
    ``test_140a_t8_git_not_determinable_prunes_nothing_and_the_plan_says_so``
    away from patching ``shutil.which`` directly.
    """
    motor_root = _init_git_repo(tmp_path / "motor")
    destination_root = tmp_path / "destination"
    project_agent = destination_root / ".agent"
    project_agent.mkdir(parents=True)
    monkeypatch.setattr(ias.shutil, "which", lambda *_a, **_k: None)

    with pytest.raises(ias.MotorCheckoutError, match=r"checkout no bare"):
        write_motor_destination_link(
            project_agent=project_agent,
            motor_root=motor_root,
            destination_root=destination_root,
            motor_version="v9.17.1",
        )

    assert not (project_agent / "config" / "motor_destination_link.json").exists()


def test_install_rejects_bare_motor_before_copy_with_actionable_output(
    tmp_path, capsys
):
    """m-02: the CLI install returns non-zero before touching the destination."""
    motor_root = _init_git_repo(tmp_path / "bare-motor", bare=True)
    template_agent = motor_root / ".agent"
    (template_agent / "agent_controller.py").parent.mkdir(parents=True)
    (template_agent / "agent_controller.py").write_text("# stub\n", encoding="utf-8")
    destination_root = tmp_path / "destination"

    rc = ias.main(
        [
            "--install",
            "--source",
            str(motor_root),
            "--dest",
            str(destination_root),
            "--allow-motor-repoint",
        ]
    )
    captured = capsys.readouterr()
    output = captured.out + captured.err

    assert rc != 0
    assert "checkout no bare" in output
    assert "install/sync desde un checkout no bare" in output
    assert not destination_root.exists()


def _read_prefix(link_file: Path) -> str | None:
    return json.loads(link_file.read_text(encoding="utf-8"))["ticket_prefix"]


def test_sync_without_prefix_preserves_existing_ticket_prefix(tmp_path):
    """WOT-2026-023i: a `--sync` without `--prefix` must NOT null the prefix.

    This is the regression the ticket had to close before it could land. The
    link file is gitignored (the installer itself adds it to the destination's
    .gitignore), so the prefix lives only on disk -- and write_motor_
    destination_link used to write `"ticket_prefix": ticket_prefix`
    unconditionally, meaning any sync without the flag silently un-declared the
    destination's namespace.

    That was survivable while prefix_resolver hardcoded a special case for WOT.
    It no longer is: with WOT resolving through the links like every other
    prefix, a null-ed workspace link makes the topology guard fail to resolve
    WOT (exit 2) and block every motor ticket.

    Mutation-to-prove: drop the preservation and this goes red with None.
    """
    link = _write_link(tmp_path, prefix="WOT")
    assert _read_prefix(link) == "WOT"

    # Re-sync with no prefix (the exact shape of `install_agent_system.py --sync`
    # invoked without --prefix).
    link = _write_link(tmp_path, prefix=None)
    assert _read_prefix(link) == "WOT"


def test_explicit_prefix_overrides_existing(tmp_path):
    """Preservation must not become stickiness: an explicit prefix still wins."""
    _write_link(tmp_path, prefix="WOT")
    link = _write_link(tmp_path, prefix="CTL")
    assert _read_prefix(link) == "CTL"


def test_new_destination_without_prefix_is_null(tmp_path):
    """A brand-new destination has nothing to preserve: the prefix stays null,
    which is the pre-existing contract for `--install` without --prefix."""
    link = _write_link(tmp_path, prefix=None)
    assert _read_prefix(link) is None


def test_clear_ticket_prefix_nulls_it_explicitly(tmp_path):
    """Nulling a prefix stays possible, but only on purpose."""
    _write_link(tmp_path, prefix="WOT")
    link = _write_link(tmp_path, prefix=None, clear_ticket_prefix=True)
    assert _read_prefix(link) is None


def test_malformed_existing_link_no_longer_degrades_to_null(tmp_path):
    """Non-sync writer paths preserve bytes and propagate the unreadable-link error.

    WOT-2026-126a-1 replaces the 023i "degrades to None" contract: a link that
    cannot be read is NOT "no prefix" -- writing `ticket_prefix: null` over it is the
    silent data loss this ticket closes. Without an explicit prefix the writer refuses
    and the unreadable file keeps its bytes."""
    link = _write_link(tmp_path, prefix="WOT")
    link.write_text("{ not json", encoding="utf-8")
    with pytest.raises(
        ias.MotorLinkUnreadableError, match="ticket_prefix no recuperable"
    ):
        _write_link(tmp_path, prefix=None)
    assert link.read_text(encoding="utf-8") == "{ not json"


def test_writer_rejects_a_broken_symlink_without_writing(tmp_path):
    """The writer treats a broken existing symlink as unreadable, not missing."""
    motor_root = tmp_path / "motor"
    _init_git_repo(motor_root)
    dest_root = tmp_path / "dest"
    project_agent = dest_root / ".agent"
    project_agent.mkdir(parents=True)
    link = project_agent / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "missing-target.json")

    with pytest.raises(ias.MotorLinkUnreadableError, match="symlink roto"):
        write_motor_destination_link(
            project_agent=project_agent,
            motor_root=motor_root,
            destination_root=dest_root,
            motor_version="v9.17.1",
        )
    assert link.is_symlink()
    assert not link.resolve(strict=False).exists()


def test_writer_rejects_non_string_existing_ticket_prefix_without_writing(tmp_path):
    """A readable non-string prefix is not silently replaced by JSON null."""
    link = _write_link(tmp_path, prefix="WOT")
    link.write_text(
        json.dumps({"motor_root": "x", "ticket_prefix": 123}), encoding="utf-8"
    )
    before = link.read_bytes()

    with pytest.raises(
        ias.MotorLinkUnreadableError, match="ticket_prefix no es string"
    ):
        _write_link(tmp_path, prefix=None)
    assert link.read_bytes() == before


# ---------------------------------------------------------------------------
# motor_sha field written into the link (WOT-2026-024j)
# ---------------------------------------------------------------------------


def test_link_contains_motor_sha_when_provided(tmp_path):
    """The written link carries motor_sha when the caller passes one.

    Mutation-to-prove: dropping the `motor_sha` key from the payload dict
    makes this KeyError/AssertionError instead of finding "deadbeef".
    """
    link = _write_link(tmp_path, prefix="WOT", motor_sha="deadbeef")
    data = json.loads(link.read_text(encoding="utf-8"))
    assert data["motor_sha"] == "deadbeef"


def test_link_motor_sha_defaults_to_unknown(tmp_path):
    """Without a motor_sha, the link degrades to 'unknown' (mirrors
    motor_version's existing 'unknown' fallback) instead of a missing key
    or None -- destination_context's drift guard relies on this sentinel."""
    link = _write_link(tmp_path, prefix="WOT")
    data = json.loads(link.read_text(encoding="utf-8"))
    assert data["motor_sha"] == "unknown"


def test_get_motor_head_sha_real_git_repo(tmp_path):
    """get_motor_head_sha resolves a real repo's HEAD sha (40 hex chars)."""
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    subprocess.run(["git", "init"], cwd=motor_root, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=motor_root,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=motor_root,
        capture_output=True,
        check=True,
    )
    (motor_root / "f.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=motor_root, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=motor_root, capture_output=True, check=True
    )

    sha = get_motor_head_sha(motor_root)
    assert sha is not None
    assert len(sha) == 40
    assert all(c in "0123456789abcdef" for c in sha)


def test_get_motor_head_sha_non_git_dir_degrades_to_none(tmp_path):
    """A plain non-git directory must NOT crash -- degrades to None (best
    effort metadata, never a gate)."""
    plain_dir = tmp_path / "not_a_repo"
    plain_dir.mkdir()
    assert get_motor_head_sha(plain_dir) is None


# ---------------------------------------------------------------------------
# WOT-2026-024d: .agent/planning/ is destination-owned
#
# The motor ships ONE seed file (planning/ticket_contracts.md); the destination's
# Contract Formation Pipeline then produces its own artifacts there. --sync
# threatened that content through TWO independent vectors, and a fix for only one
# of them is a false-green:
#   vector 1 (overwrite): copy_tree -> _copy_allowlisted_dir -> unconditional copy2
#   vector 2 (prune):     everything the motor does NOT ship looks like a residue
# Measured 2026-07-15: 9 destinations hold their own ticket_contracts.md (0 equal to
# the seed) and Upscaler gitignores .agent/, so the WOT-2026-003d git-tracked
# fail-safe leaves its 4 other CF artifacts unprotected.
# ---------------------------------------------------------------------------

# The Contract Formation set a destination owns. ticket_contracts.md is the only
# one the motor also ships: the other four exercise the prune vector specifically.
_CF_ARTIFACTS = (
    "ticket_contracts.md",
    "repo_charter.md",
    "plan_graph.md",
    "decisions.md",
    "evidence_catalog.md",
)

_MOTOR_SEED = "SEED FROM MOTOR: dogfooding contracts\n"


def _build_motor_template(tmp_path: Path) -> Path:
    """Motor template shipping ONLY the planning seed, like the real one."""
    template_root = tmp_path / "template"
    _init_git_repo(template_root)
    template_agent = template_root / ".agent"
    (template_agent / "planning").mkdir(parents=True)
    (template_agent / "planning" / "ticket_contracts.md").write_text(
        _MOTOR_SEED, encoding="utf-8"
    )
    (template_root / "MANIFEST.workspace").write_text(
        ".agent/planning/\n", encoding="utf-8"
    )
    return template_agent


def _build_destination_with_own_cf(tmp_path: Path) -> Path:
    """Destination whose planning/ holds its OWN Contract Formation artifacts.

    Ships a valid hooks_config.json so ensure_hooks_config_integrity passes and a
    full sync can reach rc == 0: otherwise the sync ABORTS mid-way and an
    end-to-end test would silently measure a truncated run (sister-audit nit).
    """
    project_agent = tmp_path / "dest" / ".agent"
    planning = project_agent / "planning"
    planning.mkdir(parents=True)
    for name in _CF_ARTIFACTS:
        (planning / name).write_text(f"DESTINATION-OWNED: {name}\n", encoding="utf-8")
    config = project_agent / "config"
    config.mkdir(parents=True)
    (config / "hooks_config.json").write_text(
        json.dumps({"version": "1", "enabled": True}), encoding="utf-8"
    )
    return project_agent


def _papers_622a(tmp_path: Path) -> tuple[Path, Path, set[str]]:
    """Create the a-01, a-02 and a-03 paper fixtures.

    Before: no fixture exists.
    During: create motor papers and destination.
    After: return paths and allowlist for the three cases.
    """
    motor_agent = tmp_path / "motor" / ".agent"
    (motor_agent / "planning" / "sub").mkdir(parents=True)
    (motor_agent / "config").mkdir(parents=True)
    (motor_agent / "planning" / "PAPEL.md").write_bytes(b"motor\n")
    (motor_agent / "planning" / "sub" / "OTRO.md").write_bytes(b"motor\n")
    (motor_agent / "config" / "agents.json").write_bytes(b"motor\n")
    destination_agent = tmp_path / "dest" / ".agent"
    destination_agent.mkdir(parents=True)
    return (
        motor_agent,
        destination_agent,
        {".agent/planning/", ".agent/config/agents.json"},
    )


def _files_622a(root: Path) -> list[str]:
    """Collect file paths for the 622a cases.

    Before: a root may contain files.
    During: collect relative POSIX paths.
    After: return them sorted.
    """
    return sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    )


def test_622a_a01_fresh_destination_gets_no_motor_papers(tmp_path, capsys) -> None:
    """a-01 proves motor papers stay home.

    Before: destination is empty.
    During: copy the allowlist.
    After: a-01 leaves only the non-owned file.
    """
    source, destination, allowlist = _papers_622a(tmp_path)

    returned = copy_tree(source, destination, allowlist=allowlist)
    output = capsys.readouterr().out
    files = _files_622a(destination)
    folders = sorted(path.name for path in destination.iterdir())
    skips = sorted(line for line in output.splitlines() if line.startswith("[SKIP]"))

    assert files == ["config/agents.json"], f"a-01 llega: {files}"
    assert sorted(path.as_posix() for path in returned) == ["config/agents.json"], (
        f"a-01 devuelve: {returned}"
    )
    assert folders == ["config"], f"a-01 carpeta: {folders}"
    assert skips == [
        "[SKIP] Destination-owned path not deposited: planning/PAPEL.md",
        "[SKIP] Destination-owned path not deposited: planning/sub/OTRO.md",
    ], f"a-01 aviso: {skips}"


def test_copy_tree_does_not_clobber_destination_planning(tmp_path):
    """DoD (b), vector 1: --sync must not overwrite the destination's contracts.

    Fails today without the no-clobber guard (measured: copy2 is unconditional).
    Mutation-1 target.
    """
    template_agent = _build_motor_template(tmp_path)
    project_agent = _build_destination_with_own_cf(tmp_path)
    owned = project_agent / "planning" / "ticket_contracts.md"
    before = hashlib.sha256(owned.read_bytes()).hexdigest()

    copy_tree(
        template_agent,
        project_agent,
        allowlist={".agent/planning/"},
    )

    after = hashlib.sha256(owned.read_bytes()).hexdigest()
    assert after == before, "sync clobbered the destination's own ticket_contracts.md"
    assert _MOTOR_SEED not in owned.read_text(encoding="utf-8")


def test_copy_tree_dry_run_per_file_respects_no_clobber(tmp_path):
    """Post-WOT-2026-025g: per-file dry-run still respects the no-clobber guard.

    History: an earlier version of copy_tree returned at its is_dir() branch
    before reaching _copy_allowlisted_dir, so a dry-run NEVER yielded per-file
    entries (directory-level granularity only, follow-up WOT-2026-025g). That
    coarser contract was pinned here and caught a vacuous assertion in the
    process (sister audit WOT-2026-024d): "dry-run does not list the
    destination-owned file as copied" passed trivially because dry-run never
    listed ANY file.

    WOT-2026-025g moved the dry_run branch to descend into
    _copy_allowlisted_dir, so dry-run now reports PER-FILE paths. This test
    pins the property that matters after that change: for a destination that
    already owns a file inside an allowlisted directory, dry-run's per-file
    list must still EXCLUDE that file (no-clobber applies before granularity)
    AND must not touch the destination's content.
    """
    template_agent = _build_motor_template(tmp_path)
    project_agent = _build_destination_with_own_cf(tmp_path)

    copied = copy_tree(
        template_agent,
        project_agent,
        dry_run=True,
        allowlist={".agent/planning/"},
    )

    # The destination-owned file must not appear in the per-file dry-run list.
    assert copied == []
    # And the DECISIVE property: a dry-run must not touch the destination at all.
    owned = project_agent / "planning" / "ticket_contracts.md"
    assert (
        owned.read_text(encoding="utf-8") == "DESTINATION-OWNED: ticket_contracts.md\n"
    )


def test_copy_tree_dry_run_reports_per_file_granularity(tmp_path):
    """WOT-2026-025g: dry-run must report per-file granularity for allowlisted dirs.

    Before fix: dry-run returns [Path("subdir")] for a directory, even if it
    contains allowlisted files.
    After fix: dry-run returns [Path("subdir/allowed.txt")] for allowlisted
    files, and excludes non-allowlisted siblings within the same directory.
    """
    source = tmp_path / "source"
    subdir = source / "subdir"
    subdir.mkdir(parents=True)
    (subdir / "allowed.txt").write_text("hello", encoding="utf-8")
    (subdir / "secret.txt").write_text("secret", encoding="utf-8")

    dest = tmp_path / "dest"
    dest.mkdir()
    dest_subdir = dest / "subdir"
    dest_subdir.mkdir()
    (dest_subdir / "allowed.txt").write_text("old content", encoding="utf-8")

    allowlist = {"subdir/allowed.txt"}

    copied = copy_tree(source, dest, dry_run=True, allowlist=allowlist)

    assert Path("subdir/allowed.txt") in copied
    assert Path("subdir/secret.txt") not in copied
    # Per-file granularity: the directory itself must not appear as an entry.
    assert Path("subdir") not in copied


def test_detect_destination_residues_excludes_destination_owned(tmp_path):
    """Vector 2 in isolation: destination-owned artifacts are not residues.

    Mutation-3 target: dropping the DESTINATION_OWNED_DIRS filter makes the four
    artifacts the motor does not ship reappear as residues (and prune deletes them).
    """
    template_agent = _build_motor_template(tmp_path)
    project_agent = _build_destination_with_own_cf(tmp_path)

    residues = detect_destination_residues(template_agent, project_agent)

    # Assert on the planning surface specifically. Other entries the motor does
    # not ship (e.g. the destination's config/) ARE legitimate residues, so a
    # blanket `== []` would fail for reasons unrelated to what this protects.
    planning_residues = [r for r in residues if r.parts and r.parts[0] == "planning"]
    assert planning_residues == [], (
        f"destination-owned CF artifacts flagged as residues: {planning_residues}"
    )


def test_sync_preserves_destination_contract_formation_end_to_end(tmp_path):
    """DoD (e): the WHOLE sync (copy + prune) must not destroy the destination's CF.

    This asserts at the level where the damage happens. The copy_tree-level tests
    above can all pass while sync_agent_system still deletes four files, because
    the second vector lives in prune_residues, not in copy_tree.

    The sandbox reproduces the Upscaler condition: dest has no .git, so
    _filter_git_tracked_residues finds nothing tracked and the WOT-2026-003d
    fail-safe does NOT protect these files.

    Asserts rc == 0 on purpose: a sync that ABORTS half-way would still leave the
    files intact and turn this into a false green (sister-audit nit).
    """
    template_agent = _build_motor_template(tmp_path)
    project_agent = _build_destination_with_own_cf(tmp_path)
    planning = project_agent / "planning"
    before = {
        name: hashlib.sha256((planning / name).read_bytes()).hexdigest()
        for name in _CF_ARTIFACTS
    }

    rc = sync_agent_system(template_agent, project_agent)

    assert rc == 0, (
        f"the sync aborted (rc={rc}); this test would measure a truncated run"
    )
    for name in _CF_ARTIFACTS:
        target = planning / name
        assert target.exists(), f"sync DELETED the destination's {name}"
        after = hashlib.sha256(target.read_bytes()).hexdigest()
        assert after == before[name], f"sync MODIFIED the destination's {name}"


def test_manifest_workspace_really_allowlists_planning():
    """Contract guard: if planning ever leaves MANIFEST.workspace, the tests above
    would keep passing VACUOUSLY (nothing to copy => nothing to clobber). This test
    pins the premise they depend on, against the real manifest.
    """
    allowlist = read_manifest_allowlist(TEMPLATE_ROOT)

    assert allowlist, "MANIFEST.workspace not found or empty"
    assert ".agent/planning/" in allowlist


# ---------------------------------------------------------------------------
# WOT-2026-020t: --untrack-existing (OPT-IN ONLY) + hard anti-fail-open barrier
# ---------------------------------------------------------------------------


def _untrack_git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout


def _build_git_destination(tmp_path: Path) -> Path:
    """Destination repo (own git init, vector WOT-2026-020r) that TRACKS the
    managed projections: link file + collaboration/ + a runtime file, plus one
    unrelated tracked file that must never be touched."""
    root = tmp_path / "dest"
    config = root / ".agent" / "config"
    config.mkdir(parents=True)
    (config / "motor_destination_link.json").write_text("{}\n", encoding="utf-8")
    (config / "hooks_config.json").write_text(
        json.dumps({"version": "1", "enabled": True}), encoding="utf-8"
    )
    collab = root / ".agent" / "collaboration"
    collab.mkdir(parents=True)
    (collab / "execution_log.md").write_text("C:/Users/x local\n", encoding="utf-8")
    runtime = root / ".agent" / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "state.json").write_text("{}\n", encoding="utf-8")
    (root / "README.md").write_text("keep me tracked\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(root), "init", "-q", "-b", "main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "add", "-A"], check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        check=True,
        capture_output=True,
    )
    return root


def test_untrack_removes_index_only_and_is_idempotent(tmp_path):
    """DoD (e): index cleared for managed entries, worktree intact, unrelated
    tracked files untouched, second run is a no-op."""
    root = _build_git_destination(tmp_path)
    motor = tmp_path / "motor"
    motor.mkdir()

    untracked = untrack_ignored_projections(root, motor_root=motor)

    assert untracked, "expected tracked managed projections to be untracked"
    assert _untrack_git(root, "ls-files", "--", ".agent/collaboration/") == ""
    assert (
        _untrack_git(
            root, "ls-files", "--", ".agent/config/motor_destination_link.json"
        )
        == ""
    )
    assert _untrack_git(root, "ls-files", "--", ".agent/runtime/") == ""
    # Worktree intact + unrelated file still tracked + nothing committed.
    assert (root / ".agent" / "collaboration" / "execution_log.md").exists()
    assert (root / ".agent" / "config" / "motor_destination_link.json").exists()
    assert "README.md" in _untrack_git(root, "ls-files")
    assert _untrack_git(root, "diff", "--cached", "--name-only") != ""
    # Idempotent: second run finds nothing tracked.
    assert untrack_ignored_projections(root, motor_root=motor) == []


def test_untrack_dry_run_does_not_mutate_index(tmp_path):
    root = _build_git_destination(tmp_path)
    motor = tmp_path / "motor"
    motor.mkdir()
    before = _untrack_git(root, "ls-files")

    would = untrack_ignored_projections(root, dry_run=True, motor_root=motor)

    assert would, "dry-run must report what it would untrack"
    assert _untrack_git(root, "ls-files") == before


def test_untrack_motor_identity_is_noop(tmp_path):
    """DoD (f): the motor itself (dogfooding) is never untracked."""
    root = _build_git_destination(tmp_path)

    assert untrack_ignored_projections(root, motor_root=root) == []
    assert _untrack_git(root, "ls-files", "--", ".agent/collaboration/") != ""


def test_untrack_without_own_git_is_noop(tmp_path):
    """Vector WOT-2026-020r: without its own .git, git would walk up; no-op."""
    root = tmp_path / "dest_nogit"
    (root / ".agent" / "collaboration").mkdir(parents=True)

    assert untrack_ignored_projections(root, motor_root=tmp_path / "motor") == []


def test_sync_without_flag_never_untracks(tmp_path):
    """DoD (d), mutation-2 of the ticket (HARD BARRIER): a sync WITHOUT
    --untrack-existing must leave the tracked set byte-identical. If this test
    ever fails, the barrier went fail-open and a routine --sync would de-track
    published repos through the back door."""
    template_agent = _build_motor_template(tmp_path)
    root = _build_git_destination(tmp_path)
    project_agent = root / ".agent"
    before = _untrack_git(root, "ls-files")

    rc = sync_agent_system(template_agent, project_agent)

    assert rc == 0, f"sync aborted (rc={rc}); this would measure a truncated run"
    assert _untrack_git(root, "ls-files") == before, (
        "FAIL-OPEN: sync without --untrack-existing changed the tracked set"
    )


def test_sync_with_flag_untracks(tmp_path):
    """Positive control pairing the mutation-2 test: without it, a sync that
    silently IGNORED untrack_existing would pass the barrier test vacuously."""
    template_agent = _build_motor_template(tmp_path)
    root = _build_git_destination(tmp_path)
    project_agent = root / ".agent"

    rc = sync_agent_system(template_agent, project_agent, untrack_existing=True)

    assert rc == 0
    assert _untrack_git(root, "ls-files", "--", ".agent/collaboration/") == ""
    assert (root / ".agent" / "collaboration" / "execution_log.md").exists()


def test_install_calls_untrack_only_with_flag(tmp_path, monkeypatch):
    """DoD (d), install path: the untrack call happens IFF the flag was passed.
    (A fresh install has nothing tracked, so the observable contract here is
    the call gate itself, patched at the real call-site name.)"""
    calls: list[Path] = []
    monkeypatch.setattr(
        ias, "untrack_ignored_projections", lambda root, **kw: calls.append(root)
    )
    template_agent = _build_motor_template(tmp_path)

    install_agent_system(template_agent, tmp_path / "d1" / ".agent")
    assert calls == [], "install WITHOUT the flag must never invoke untrack"

    install_agent_system(
        template_agent, tmp_path / "d2" / ".agent", untrack_existing=True
    )
    assert calls == [tmp_path / "d2"], "install WITH the flag must invoke untrack"


# ---------------------------------------------------------------------------
# WOT-2026-024h: the motor stops versioning .agent/planning/ticket_contracts.md
#
# DEC-024H-001 chose option (c): no seed, no neutral placeholder, no change to
# validate_contract_formation. The motor shipped 49881 B with 3 REAL dogfooding
# contracts (021k/023r/023s) that landed in EVERY fresh destination (measured
# 2026-07-21 by a real --install into a clean tmp dir: 3 '## WOT-' headers).
#
# Scope note: .agent/planning/ STAYS in MANIFEST.workspace on purpose. It is what
# keeps the DESTINATION's own Contract Formation artifacts safe from the --sync
# prune (WOT-2026-024d). Probed: with no seed file present, copy_tree deposits
# nothing at all -- not even an empty planning/ dir -- so removing the file is
# sufficient and removing the manifest entry would REGRESS 024d.
# ---------------------------------------------------------------------------


def test_motor_ships_no_ticket_contracts_seed():
    """C1': the seed file must not exist in the motor's distributable surface.

    Nace ROJO: the file exists and is git-tracked at HEAD ecd496c.
    """
    seed = TEMPLATE_ROOT / ".agent" / "planning" / "ticket_contracts.md"

    assert not seed.exists(), (
        "the motor must not ship .agent/planning/ticket_contracts.md "
        "(DEC-024H-001 option (c)); it travels to every fresh destination"
    )


def test_fresh_install_deposits_no_real_wot_contracts(tmp_path):
    """C3': a fresh install must not deposit REAL WOT contracts.

    Asserts on the OUTCOME at the destination (where the damage lands), not on
    the absence of a file: this stays meaningful even if the seed returns under
    another name.
    """
    project_agent = tmp_path / "dest" / ".agent"
    project_agent.mkdir(parents=True)

    copy_tree(
        TEMPLATE_ROOT / ".agent",
        project_agent,
        allowlist=read_manifest_allowlist(TEMPLATE_ROOT),
    )

    contracts = project_agent / "planning" / "ticket_contracts.md"
    if not contracts.exists():
        return  # nothing deposited: the C1' end-state
    body = contracts.read_text(encoding="utf-8-sig")
    leaked = re.findall(r"^##\s+WOT-\d{4}-\d+[a-z]?", body, flags=re.MULTILINE)
    assert leaked == [], f"fresh install deposited real WOT contracts: {leaked}"


def test_destination_can_still_bootstrap_planning_from_templates():
    """C3' other half: removing the seed must not orphan the destination.

    The documented bootstrap (docs/contract_formation/README.md:26) is copying the
    templates. If those disappear, the destination has no route to a planning set
    and (c) would have degraded into option (a).
    """
    templates = TEMPLATE_ROOT / "docs" / "contract_formation" / "templates"

    assert (templates / "ticket_contract.md").exists(), (
        "the destination bootstraps its planning by copying this template"
    )


# WOT-2026-053h: `motor_workspace_root` -- el dato que evita que un escalado
# aterrice en el buzon equivocado. Medido 2026-08-09: el link tenia 8 campos y
# NINGUNO nombraba el workspace del motor, asi que un destino que escalaba no
# tenia de donde sacar la ruta y el sobre acabo en su PROPIO buzon (forma
# correcta, superficie equivocada, rc=0 y cero senal de error).
def test_read_motor_workspace_root_resolves_declared_sibling(tmp_path):
    """Con declaracion valida, resuelve el hermano; sin ella, None.

    Mutation-to-prove: si `read_motor_workspace_root` devolviera siempre None,
    la primera asercion cae; si ignorase la existencia del directorio, cae la
    de `no_existe`.
    """
    motor = tmp_path / "motor"
    (motor / ".agent" / "config").mkdir(parents=True)
    (tmp_path / "ws").mkdir()
    decl = motor / ".agent" / "config" / "motor_workspace.txt"

    assert ias.read_motor_workspace_root(motor) is None, "sin fichero -> None"

    decl.write_text("# comentario\n\nws\n", encoding="utf-8")
    assert ias.read_motor_workspace_root(motor) == (tmp_path / "ws").resolve(), (
        "salta comentarios y lineas vacias hasta el primer NOMBRE real"
    )

    decl.write_text("no_existe\n", encoding="utf-8")
    assert ias.read_motor_workspace_root(motor) is None, (
        "un nombre que no es un directorio existente NO se acepta"
    )


def test_read_motor_workspace_root_rejects_paths_not_names(tmp_path):
    """Solo NOMBRES: una ruta (absoluta o con separador) se rechaza.

    Es la barrera de portabilidad: aceptar una ruta absoluta dejaria que el
    motor nombrase una maquina concreta. Mutation-to-prove: quitar la guarda de
    separadores hace que estas tres aserciones encuentren un Path en vez de None.
    """
    motor = tmp_path / "motor"
    (motor / ".agent" / "config").mkdir(parents=True)
    decl = motor / ".agent" / "config" / "motor_workspace.txt"
    bs = chr(92)
    for bad in [f"C:{bs}ruta{bs}absoluta", "sub/dir", "..", "# solo comentario"]:
        decl.write_text(bad + "\n", encoding="utf-8")
        assert ias.read_motor_workspace_root(motor) is None, f"debe rechazar {bad!r}"


def test_link_carries_motor_workspace_root_and_degrades_to_none(tmp_path):
    """El link propaga el campo; sin declaracion queda None, nunca inventado.

    `None` es un resultado NORMAL del contrato: el emisor del escalado cae a su
    fallback declarado en vez de deducir una ruta. Mutation-to-prove: omitir la
    clave del payload hace fallar la asercion de pertenencia.
    """
    link = _write_link(tmp_path, prefix="WOT")
    data = json.loads(link.read_text(encoding="utf-8"))
    assert "motor_workspace_root" in data, "el campo debe existir SIEMPRE"
    assert data["motor_workspace_root"] is None, (
        "un motor sin declaracion deja el campo a null, no a una ruta adivinada"
    )


def test_link_populates_workspace_root_when_declaration_exists(tmp_path):
    """WOT-2026-060b: un motor que declara motor_workspace.txt ve el campo
    populated en el link; el generador no lo ignora.

    El defecto medido: el link de v_audio tenia el campo a null porque el motor
    NO tenia el fichero de declaracion. Cuando el fichero existe y apunta a un
    directorio valido, el generador debe rellenar el campo con la ruta resuelta.

    Mutation-to-prove: si `write_motor_destination_link` no llama a
    `read_motor_workspace_root` (o lo ignora), el campo sigue None a pesar de
    que el motor declara su workspace.
    """
    motor = tmp_path / "motor"
    _init_git_repo(motor)
    (motor / ".agent" / "config").mkdir(parents=True)
    ws = tmp_path / "dogfood_workspace"
    ws.mkdir()
    decl = motor / ".agent" / "config" / "motor_workspace.txt"
    decl.write_text("dogfood_workspace\n", encoding="utf-8")

    project_agent = tmp_path / "dest" / ".agent"
    project_agent.mkdir(parents=True)

    link = project_agent / "config" / "motor_destination_link.json"
    write_motor_destination_link(
        project_agent=project_agent,
        motor_root=motor,
        destination_root=tmp_path / "dest",
        motor_version="v9.17.1",
        ticket_prefix="WOT",
    )

    data = json.loads(link.read_text(encoding="utf-8"))
    assert "motor_workspace_root" in data
    expected = str((motor.parent / "dogfood_workspace").resolve())
    assert data["motor_workspace_root"] == expected, (
        f"el generador no rellenó el campo: esperaba {expected}, "
        f"got {data.get('motor_workspace_root')}"
    )


def test_sync_preserves_existing_motor_workspace_root(tmp_path):
    """I1: sync conserva un workspace previo del mismo motor."""
    link = _write_link(tmp_path, prefix="WOT")
    workspace = tmp_path / "existing-workspace"
    workspace.mkdir()
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = str(workspace)
    link.write_text(json.dumps(payload), encoding="utf-8")

    _write_link(tmp_path, prefix=None)

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] == str(
        workspace
    )


def test_sync_with_explicit_prefix_preserves_existing_motor_workspace_root(tmp_path):
    """I1: un prefijo explícito no debe saltarse la cadena del workspace."""
    link = _write_link(tmp_path, prefix="WOT")
    workspace = tmp_path / "existing-workspace"
    workspace.mkdir()
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = str(workspace)
    link.write_text(json.dumps(payload), encoding="utf-8")

    _write_link(tmp_path, prefix="WOT")

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] == str(
        workspace
    )


def test_sync_discards_non_directory_existing_motor_workspace_root(tmp_path, capsys):
    """I2a: un previo que ya no es directorio no se reutiliza."""
    link = _write_link(tmp_path, prefix="WOT")
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = str(tmp_path / "deleted-workspace")
    link.write_text(json.dumps(payload), encoding="utf-8")

    _write_link(tmp_path, prefix=None)

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] is None
    assert "motor_workspace_root" in capsys.readouterr().out


def test_sync_discards_existing_motor_workspace_root_from_other_motor(tmp_path):
    """I2b: un previo perteneciente a otro motor no se reutiliza."""
    link = _write_link(tmp_path, prefix="WOT")
    workspace = tmp_path / "existing-workspace"
    workspace.mkdir()
    other_motor = _init_git_repo(tmp_path / "other-motor")
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = str(workspace)
    payload["motor_root"] = str(other_motor)
    link.write_text(json.dumps(payload), encoding="utf-8")

    _write_link(tmp_path, prefix=None)

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] is None


def test_sync_uses_motor_own_backup_workspace_root_with_warning(tmp_path, capsys):
    """I3: el link propio del motor sirve como respaldo explícito."""
    motor = tmp_path / "motor"
    _init_git_repo(motor)
    workspace = tmp_path / "motor-own-workspace"
    workspace.mkdir()
    own_link = motor / ".agent" / "config" / "motor_destination_link.json"
    own_link.parent.mkdir(parents=True)
    own_link.write_text(
        json.dumps({"motor_root": str(motor), "destination_root": str(workspace)}),
        encoding="utf-8",
    )
    destination = tmp_path / "dest"
    project_agent = destination / ".agent"
    project_agent.mkdir(parents=True)

    write_motor_destination_link(
        project_agent=project_agent,
        motor_root=motor,
        destination_root=destination,
        motor_version="v9.17.1",
    )

    data = json.loads(
        (project_agent / "config" / "motor_destination_link.json").read_text(
            encoding="utf-8"
        )
    )
    assert data["motor_workspace_root"] == str(workspace)
    assert "respaldo" in capsys.readouterr().out


def test_sync_rejects_existing_motor_workspace_root_owned_by_other_workspace_motor(
    tmp_path,
):
    """I4: el link propio del workspace previo puede invalidar su valor."""
    link = _write_link(tmp_path, prefix="WOT")
    workspace = tmp_path / "foreign-workspace"
    workspace.mkdir()
    other_motor = _init_git_repo(tmp_path / "other-motor")
    own_link = workspace / ".agent" / "config" / "motor_destination_link.json"
    own_link.parent.mkdir(parents=True)
    own_link.write_text(json.dumps({"motor_root": str(other_motor)}), encoding="utf-8")
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = str(workspace)
    link.write_text(json.dumps(payload), encoding="utf-8")

    _write_link(tmp_path, prefix=None)

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] is None


def test_sync_accepts_existing_workspace_without_own_link(tmp_path):
    """I4 fail-open: la ausencia del link secundario no invalida el previo."""
    link = _write_link(tmp_path, prefix="WOT")
    workspace = tmp_path / "workspace-without-link"
    workspace.mkdir()
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = str(workspace)
    link.write_text(json.dumps(payload), encoding="utf-8")

    _write_link(tmp_path, prefix=None)

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] == str(
        workspace
    )


def test_sync_rejects_unreadable_existing_motor_workspace_link(tmp_path, monkeypatch):
    """I5a: un link previo corrupto no se degrada silenciosamente."""
    link = _write_link(tmp_path, prefix="WOT")
    link.write_text("{ not json", encoding="utf-8")
    monkeypatch.setattr(ias, "_read_existing_ticket_prefix", lambda _link: "WOT")

    with pytest.raises(ias.MotorLinkUnreadableError, match="ilegible"):
        _write_link(tmp_path, prefix=None)


def test_sync_with_explicit_prefix_tolerates_corrupt_link_and_uses_backup(
    tmp_path,
):
    """I5b: un prefijo explícito tolera el link ilegible y usa el respaldo."""
    link = _write_link(tmp_path, prefix="WOT")
    motor = tmp_path / "motor"
    workspace = tmp_path / "declared-workspace"
    workspace.mkdir()
    own_link = motor / ".agent" / "config" / "motor_destination_link.json"
    own_link.parent.mkdir(parents=True, exist_ok=True)
    own_link.write_text(
        json.dumps({"motor_root": str(motor), "destination_root": str(workspace)}),
        encoding="utf-8",
    )
    link.write_text("{ not json", encoding="utf-8")

    _write_link(tmp_path, prefix="WOT")

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] == str(
        workspace.resolve()
    )


def test_sync_rejects_non_string_existing_motor_workspace_root(tmp_path, monkeypatch):
    """I5b: el tipo inválido del previo es un error de lectura."""
    link = _write_link(tmp_path, prefix="WOT")
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = ["not", "a", "path"]
    link.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(ias, "_read_existing_ticket_prefix", lambda _link: "WOT")

    with pytest.raises(ias.MotorLinkUnreadableError, match="no es string"):
        _write_link(tmp_path, prefix=None)


def test_sync_with_explicit_prefix_rejects_non_string_motor_workspace_root(tmp_path):
    """I5c: un campo no-string falla incluso con prefijo explícito."""
    link = _write_link(tmp_path, prefix="WOT")
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = ["not", "a", "path"]
    link.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ias.MotorLinkUnreadableError, match="no es string"):
        _write_link(tmp_path, prefix="WOT")


def test_declared_motor_workspace_root_wins_over_existing_link(tmp_path):
    """I6: la declaración del motor tiene precedencia sobre el previo."""
    link = _write_link(tmp_path, prefix="WOT")
    previous = tmp_path / "previous-workspace"
    declared = tmp_path / "declared-workspace"
    previous.mkdir()
    declared.mkdir()
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = str(previous)
    link.write_text(json.dumps(payload), encoding="utf-8")
    decl = tmp_path / "motor" / ".agent" / "config" / "motor_workspace.txt"
    decl.parent.mkdir(parents=True, exist_ok=True)
    decl.write_text("declared-workspace\n", encoding="utf-8")

    _write_link(tmp_path, prefix=None)

    assert json.loads(link.read_text(encoding="utf-8"))["motor_workspace_root"] == str(
        declared.resolve()
    )


def test_sync_warns_when_no_motor_workspace_source_exists(tmp_path, capsys):
    """I7: ausencia total deja None y explica cómo remediarla."""
    link = _write_link(tmp_path, prefix="WOT")
    _write_link(tmp_path, prefix=None)

    data = json.loads(link.read_text(encoding="utf-8"))
    output = capsys.readouterr().out
    assert data["motor_workspace_root"] is None
    assert "motor_workspace.txt" in output
    assert "link propio del motor" in output


# ---------------------------------------------------------------------------
# WOT-2026-140a: `--sync` no pisa ni poda la configuracion del destino.
#
# Medido 2026-10-31 sobre destinos sinteticos aislados (nunca un destino real):
# `agents.json` y `hooks_config.json` se pisaban en TODOS los estados git y el
# dry-run solo los contaba; `project-map.json`, `destination_profile.json`,
# `*.local.json` y los `.bak` de la migracion se podaban si no estaban versionados;
# un motor con `project-map.json` propio lo copiaba encima del del destino; y con un
# hooks_config invalido en el motor el sync copiaba y podaba y SOLO DESPUES salia
# con rc=1. Estados del destino: T versionado, I ignorado, U sin versionar, N sin .git.
# ---------------------------------------------------------------------------

_MOTOR_AGENTS_140A = {
    "schema_version": "1.4",
    "active_profile": "engine-dev",
    "backends": {"motor": {}},
    "ensemble_profiles": {"p": 1},
    "role_mapping": {"builder": {"backend": "motor"}},
}
_MOTOR_HOOKS_140A = {"version": "1.0", "enabled": True}
_MANIFEST_140A = "\n".join(
    [
        ".agent/.version_manifest.json",
        ".agent/config/hooks_config.json",
        ".agent/config/agents.json",
        ".agent/config/motor_destination_link.json",
        ".agent/config/destination_context.json",
        ".agent/context/project-map.json",
        ".agent/context/destination_map.md",
        ".agent/planning/",
        "",
    ]
)
_PLAN_BACKUP_140A = "runtime/sync_backups/<ts>"
_BAK_NAME_140A = "config/agents.json.bak.20260101T000000Z"


def _jdump(obj: object) -> str:
    return json.dumps(obj, indent=2) + "\n"


def _motor_140a(
    tmp_path: Path,
    *,
    hooks: object = None,
    agents: object = None,
    with_map: bool = False,
    with_profile: bool = False,
    with_context_dir: bool = True,
) -> Path:
    """Synthetic motor with the REAL manifest entries; returns its ``.agent`` dir."""
    root = tmp_path / "motor"
    _init_git_repo(root)
    agent = root / ".agent"
    (agent / "config").mkdir(parents=True)
    (agent / "agent_controller.py").write_text("# stub\n", encoding="utf-8")
    (agent / ".version_manifest.json").write_text(
        '{"version": "9.9"}\n', encoding="utf-8"
    )
    (agent / "config" / "agents.json").write_text(
        _jdump(agents or _MOTOR_AGENTS_140A), encoding="utf-8"
    )
    (agent / "config" / "hooks_config.json").write_text(
        _jdump(hooks or _MOTOR_HOOKS_140A), encoding="utf-8"
    )
    if with_map or with_context_dir:
        (agent / "context").mkdir()
        (agent / "context" / "destination_map.md").write_text(
            "# map\n", encoding="utf-8"
        )
    if with_map:
        (agent / "context" / "project-map.json").write_text(
            json.dumps({"MARK": "MOTOR_MAP"}), encoding="utf-8"
        )
    if with_profile:
        (agent / "config" / "destination_profile.json").write_text(
            json.dumps({"MARK": "MOTOR_PROFILE"}), encoding="utf-8"
        )
    (root / "MANIFEST.workspace").write_text(_MANIFEST_140A, encoding="utf-8")
    return agent


def _dest_files_140a() -> dict[str, str]:
    return {
        "config/agents.json": _jdump(
            {
                "schema_version": "1.4",
                "active_profile": "host-project",
                "content_role_mapping": {"MARK": "DEST"},
                "role_mapping": {"builder": {"backend": "dest"}},
            }
        ),
        "config/hooks_config.json": _jdump(_MOTOR_HOOKS_140A),
        "context/project-map.json": json.dumps({"MARK": "DEST_MAP"}),
        "config/destination_profile.json": json.dumps({"MARK": "DEST_PROFILE"}),
        "config/agents.local.json": json.dumps({"role_mapping": {"revisor": {}}}),
        "config/hooks_config.local.json": json.dumps({"MARK": "LOCAL_HOOKS"}),
        _BAK_NAME_140A: "{}\n",
    }


def _git_140a(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


def _dest_140a(
    tmp_path: Path,
    state: str,
    *,
    files: dict[str, str] | None = None,
    name: str = "dest",
    extra: dict[str, str] | None = None,
) -> Path:
    """Destination repo; ``state`` applies to every file in ``files`` (+ ``extra``).

    T = committed, I = gitignored, U = untracked, N = no ``.git`` at all.
    """
    root = tmp_path / name
    agent = root / ".agent"
    agent.mkdir(parents=True)
    contents = dict(_dest_files_140a() if files is None else files)
    contents.update(extra or {})
    for rel, text in contents.items():
        target = agent / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    (root / "README.md").write_text("keep tracked\n", encoding="utf-8")
    if state != "N":
        ignored = [f".agent/{rel}" for rel in contents] if state == "I" else []
        (root / ".gitignore").write_text(
            "".join(f"{line}\n" for line in ignored), encoding="utf-8"
        )
        _git_140a(root, "init", "-q", "-b", "main")
        _git_140a(root, "add", ".gitignore", "README.md")
        if state == "T":
            _git_140a(root, "add", "-f", ".agent")
        _git_140a(root, "commit", "-q", "-m", "fixture")
    return root


def _tree_140a(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts or not os.path.lexists(path):
            continue
        if ias.is_link_like(path):
            try:
                link_value = os.readlink(path)
            except OSError:
                link_value = "<unreadable-link>"
            payload = f"LINK:{link_value}".encode()
        elif path.is_file():
            payload = path.read_bytes()
        else:
            continue
        out[rel.as_posix()] = hashlib.sha256(payload).hexdigest()
    return out


def _sync_140a(motor_agent: Path, dest: Path, capsys, **kwargs) -> tuple[int, str]:
    # Existing 140a tests exercise unrelated copy/prune behavior.  Their prior
    # successful runs include the historical profile flip, so keep that explicit
    # while 155a adds dedicated rejection coverage for an omitted --yes.
    kwargs.setdefault("auto_yes", True)
    rc = ias.sync_agent_system(motor_agent, dest / ".agent", **kwargs)
    return rc, capsys.readouterr().out


def _plan_lines_140a(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if ln.startswith("[PLAN]")]


@pytest.mark.parametrize("state", ["T", "I", "U", "N"])
def test_140a_t1_existing_agents_json_survives_sync_byte_for_byte(
    tmp_path, capsys, state
):
    """T1 (DoD 1): an agents.json the destination already has is never overwritten,
    whatever its git state (the old sync overwrote it in all four).

    C4: the fixture's ``active_profile`` is ALREADY ``host-project`` so the flip has
    nothing to rewrite and the comparison is byte for byte. The flip itself is T3.
    Mutation-to-prove: drop ``config/agents.json`` from DESTINATION_NOCLOBBER_FILES
    (or make the no-clobber depend on git tracking) and this goes red.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, state)
    target = dest / ".agent" / "config" / "agents.json"
    before = target.read_bytes()

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert target.read_bytes() == before
    assert "[PLAN] PROTECT config/agents.json" in out


def test_140a_t2_missing_agents_json_is_deposited_and_flipped(tmp_path, capsys):
    """T2 (DoD 5): "new" means absent at planning time, so a destination without
    agents.json still receives the motor's seed (flipped to host-project).

    Mutation-to-prove: a no-clobber with no "absent" branch leaves it missing.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(
        tmp_path, "U", files={"config/hooks_config.json": _jdump(_MOTOR_HOOKS_140A)}
    )
    target = dest / ".agent" / "config" / "agents.json"
    assert not target.exists()

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    seeded = json.loads(target.read_text(encoding="utf-8"))
    assert seeded["active_profile"] == "host-project"
    assert seeded["backends"] == _MOTOR_AGENTS_140A["backends"]
    assert "[PLAN] COPY    config/agents.json" in out
    assert not (dest / ".agent" / "runtime" / "sync_backups").exists()


def test_140a_t3_flip_changes_only_active_profile_and_backs_up_first(tmp_path, capsys):
    """T3 (DoD 4): the profile flip is still applied to a destination-owned
    agents.json that says ``engine-dev``, rewrites ONLY that key, and saves the
    original first.

    C4: this is the test that covers the flip; T1 uses ``host-project`` fixtures.
    Mutation-to-prove: a flip that rewrites the file from the motor's copy drops
    ``content_role_mapping`` and goes red; one without the backup fails the last assert.
    """
    motor = _motor_140a(tmp_path)
    original = {
        "schema_version": "1.4",
        "active_profile": "engine-dev",
        "content_role_mapping": {"MARK": "DEST"},
        "llm_fallback": {"MARK": "DEST"},
    }
    dest = _dest_140a(
        tmp_path,
        "U",
        files={
            "config/agents.json": _jdump(original),
            "config/hooks_config.json": _jdump(_MOTOR_HOOKS_140A),
        },
    )
    target = dest / ".agent" / "config" / "agents.json"
    original_bytes = target.read_bytes()

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert (
        "[PLAN] FLIP    config/agents.json  (active_profile engine-dev -> host-project; "
        f"backup -> {_PLAN_BACKUP_140A}/config/agents.json)"
    ) in out
    assert json.loads(target.read_text(encoding="utf-8")) == {
        **original,
        "active_profile": "host-project",
    }
    backups = list(
        (dest / ".agent" / "runtime" / "sync_backups").glob("*/config/agents.json")
    )
    assert len(backups) == 1
    assert backups[0].read_bytes() == original_bytes


def test_155a_sync_rejects_engine_profile_without_yes_before_any_write(
    tmp_path, capsys
):
    """The profile transition is now an explicit confirmation boundary."""
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(
        tmp_path,
        "U",
        files={
            "config/agents.json": _jdump(
                {"schema_version": "1.4", "active_profile": "engine-dev"}
            ),
            "config/hooks_config.json": _jdump(_MOTOR_HOOKS_140A),
        },
    )
    before = _tree_140a(dest)

    rc, out = _sync_140a(
        motor,
        dest,
        capsys,
        auto_yes=False,
        require_yes_for_profile_flip=True,
    )

    assert rc == 1
    assert "P9" in out and "--yes" in out
    assert _tree_140a(dest) == before


def test_155a_sync_rejects_invalid_settings_byte_for_byte_before_any_write(
    tmp_path, capsys
):
    """Invalid JSON must fail closed rather than returning sync success mid-flight."""
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    settings = dest / ".claude" / "settings.json"
    settings.parent.mkdir()
    raw = b"{ not json"
    settings.write_bytes(raw)
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 1
    assert "P8" in out and "ningun paso" in out
    assert settings.read_bytes() == raw
    assert _tree_140a(dest) == before


@pytest.mark.parametrize(
    "raw",
    [
        b"{ not json",
        b"[]",
        b'{"hooks": []}',
        b'{"hooks": {"PreToolUse": {}}}',
        b'{"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": {}}]}}',
    ],
)
def test_155a_cli_install_p8_rejects_malformed_settings_before_any_write(tmp_path, raw):
    """Install applies the same fail-safe P8 boundary as sync."""
    motor_agent = _motor_140a(tmp_path)
    dest = tmp_path / "install-malformed"
    settings = dest / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_bytes(raw)
    before = _tree_140a(dest)

    rc, out = _cli_install_155a(motor_agent.parent, dest, "--yes")

    assert rc == 1, out
    assert "P8" in out
    assert _tree_140a(dest) == before


def test_155a_source_without_git_requires_matching_link_or_override(tmp_path):
    """Decision table: no-Git source is safe only when an existing link owns it."""
    source = tmp_path / "portable-source"
    (source / ".agent").mkdir(parents=True)
    (source / ".agent" / "agent_controller.py").write_text("# stub\n")
    dest = tmp_path / "dest"
    (dest / ".agent" / "config").mkdir(parents=True)

    assert "P10" in ias._source_repoint_problem(source, dest, False)
    assert ias._source_repoint_problem(source, dest, True) is None

    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.write_text(json.dumps({"motor_root": str(source)}), encoding="utf-8")
    assert ias._source_repoint_problem(source, dest, False) is None

    relative = os.path.relpath(source, link.parent)
    link.write_text(json.dumps({"motor_root": relative}), encoding="utf-8")
    assert "P10" in ias._source_repoint_problem(source, dest, False)

    # No single verifiable base exists for a relative motor_root: whether it is
    # spelled from the link directory or from the destination root, P10 fails
    # closed and only the explicit override admits it.
    relative_to_dest = os.path.relpath(source, dest)
    link.write_text(json.dumps({"motor_root": relative_to_dest}), encoding="utf-8")
    assert "P10" in ias._source_repoint_problem(source, dest, False)
    assert ias._source_repoint_problem(source, dest, True) is None

    other_source = tmp_path / "other-source"
    other_source.mkdir()
    link.write_text(json.dumps({"motor_root": str(other_source)}), encoding="utf-8")
    assert "P10" in ias._source_repoint_problem(source, dest, False)

    source_sub = tmp_path / "portable-source-sub"
    source_sub.mkdir()
    link.write_text(json.dumps({"motor_root": str(source_sub)}), encoding="utf-8")
    assert "P10" in ias._source_repoint_problem(source, dest, False)


@pytest.mark.parametrize(
    ("branch", "with_upstream", "allowed"),
    [
        ("main", False, True),
        ("master", False, True),
        ("topic", False, True),
        ("topic", True, True),
    ],
)
def test_155a_unlinked_source_branch_and_upstream_decision_table(
    tmp_path, branch, with_upstream, allowed
):
    """P10 admits only the first Git worktree, regardless of branch/upstream."""
    source = tmp_path / f"source-{branch}-{with_upstream}"
    source.mkdir()
    _git_140a(source, "init", "-q", "-b", branch)
    (source / ".agent").mkdir()
    (source / ".agent" / "agent_controller.py").write_text("# stub\n")
    _git_140a(source, "add", ".agent/agent_controller.py")
    _git_140a(source, "commit", "-qm", "seed")
    if with_upstream:
        remote = tmp_path / f"remote-{branch}.git"
        remote.mkdir()
        _git_140a(remote, "init", "--bare", "-q")
        _git_140a(source, "remote", "add", "origin", str(remote))
        _git_140a(source, "push", "-qu", "origin", branch)

    dest = tmp_path / f"dest-{branch}-{with_upstream}"
    (dest / ".agent").mkdir(parents=True)
    problem = ias._source_repoint_problem(source, dest, False)
    assert (problem is None) is allowed
    if not allowed:
        assert "P10" in problem


def test_155a_link_match_normalizes_slashes_drive_case_and_trailing_separator(
    tmp_path,
):
    """A link match is path-semantic, while a sibling remains a negative control."""
    source = tmp_path / "source"
    source.mkdir()
    dest = tmp_path / "dest"
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    rendered = str(source).replace("\\", "/") + "/"
    if len(rendered) > 1 and rendered[1] == ":":
        rendered = rendered[0].swapcase() + rendered[1:]
    link.write_text(json.dumps({"motor_root": rendered}), encoding="utf-8")
    assert ias._source_repoint_problem(source, dest, False) is None
    link.write_text(
        json.dumps({"motor_root": str(tmp_path / "sibling")}), encoding="utf-8"
    )
    assert "P10" in ias._source_repoint_problem(source, dest, False)


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_155a_link_match_resolves_directory_links_and_rejects_sibling(tmp_path, kind):
    """A symlink/junction alias is accepted only when it resolves to the link root."""
    source = tmp_path / "source"
    source.mkdir()
    alias = tmp_path / "alias"
    _make_link_148a(kind, alias, source)
    dest = tmp_path / "dest"
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({"motor_root": str(source)}), encoding="utf-8")
    assert ias._source_repoint_problem(alias, dest, False) is None
    link.write_text(
        json.dumps({"motor_root": str(tmp_path / "sibling")}), encoding="utf-8"
    )
    assert "P10" in ias._source_repoint_problem(alias, dest, False)


@pytest.mark.skipif(
    os.name != "nt", reason="UNC \\\\localhost\\c$ solo existe en Windows"
)
def test_155a_link_match_normalizes_unc_paths_with_negative_control(tmp_path):
    """UNC paths use the same normalized equality rule without touching the share."""
    dest = tmp_path / "dest"
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_root": r"\\\\LOCALHOST\\C$\\Users\\FDL\\Motor\\"}),
        encoding="utf-8",
    )
    assert (
        ias._source_repoint_problem(
            Path(r"\\\\localhost\\c$\\Users\\fdl\\Motor"), dest, False
        )
        is None
    )
    link.write_text(
        json.dumps({"motor_root": r"\\\\localhost\\c$\\Users\\fdl\\Other"}),
        encoding="utf-8",
    )
    assert "P10" in ias._source_repoint_problem(
        Path(r"\\\\localhost\\c$\\Users\\fdl\\Motor"), dest, False
    )


def test_155a_source_without_link_requires_primary_git_worktree(tmp_path):
    """An unowned source must be Git's primary worktree, never detached HEAD."""
    source = tmp_path / "source"
    source.mkdir()
    _git_140a(source, "init", "-q", "-b", "main")
    (source / ".agent").mkdir()
    (source / ".agent" / "agent_controller.py").write_text("# stub\n")
    _git_140a(source, "add", ".agent/agent_controller.py")
    _git_140a(
        source,
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "user.name=test",
        "commit",
        "-qm",
        "seed",
    )
    dest = tmp_path / "dest"
    (dest / ".agent").mkdir(parents=True)

    assert ias._source_repoint_problem(source, dest, False) is None

    _git_140a(source, "checkout", "--quiet", "--detach", "HEAD")
    assert ias._is_primary_git_checkout(source)
    assert ias._source_repoint_problem(source, dest, False) is None


def test_155a_source_without_link_rejects_secondary_worktree(tmp_path):
    """An unowned secondary worktree is not the checkout permitted by rule (c)."""
    source = tmp_path / "source"
    source.mkdir()
    _git_140a(source, "init", "-q", "-b", "main")
    (source / ".agent").mkdir()
    (source / ".agent" / "agent_controller.py").write_text("# stub\n")
    _git_140a(source, "add", ".agent/agent_controller.py")
    _git_140a(source, "commit", "-qm", "seed")
    secondary = tmp_path / "secondary"
    _git_140a(source, "worktree", "add", "-q", "-b", "topic", str(secondary))
    dest = tmp_path / "dest"
    (dest / ".agent").mkdir(parents=True)
    assert not ias._is_primary_git_checkout(secondary)
    assert "P10" in ias._source_repoint_problem(secondary, dest, False)


def test_155a_matching_link_allows_secondary_worktree_but_absent_link_rejects(
    tmp_path,
):
    """Decision table: matching ownership wins; absent ownership requires primary."""
    primary = tmp_path / "primary"
    primary.mkdir()
    _git_140a(primary, "init", "-q", "-b", "main")
    (primary / ".agent").mkdir()
    (primary / ".agent" / "agent_controller.py").write_text("# stub\n")
    _git_140a(primary, "add", ".agent/agent_controller.py")
    _git_140a(primary, "commit", "-qm", "seed")
    secondary = tmp_path / "secondary"
    _git_140a(primary, "worktree", "add", "-q", "-b", "topic", str(secondary))
    dest = tmp_path / "dest"
    config = dest / ".agent" / "config"
    config.mkdir(parents=True)

    # Existing link ownership permits the secondary worktree, even though it is
    # not the primary checkout required by rule (c) when ownership is absent.
    link = config / "motor_destination_link.json"
    link.write_text(json.dumps({"motor_root": str(secondary)}), encoding="utf-8")
    assert ias._source_repoint_problem(secondary, dest, False) is None

    link.unlink()
    assert "P10" in ias._source_repoint_problem(secondary, dest, False)


def test_155a_real_sync_from_declared_temp_checkout_makes_portability_check_pass(
    tmp_path,
):
    """The production CLI migrates a real legacy settings file, then the real gate passes."""
    source = tmp_path / "canonical-source"
    clone = subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(TEMPLATE_ROOT), str(source)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert clone.returncode == 0, clone.stderr
    dest = tmp_path / "destination"
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({"motor_root": str(source)}), encoding="utf-8")
    hooks: dict[str, list[dict]] = {}
    for (event, matcher), commands in ias._LEGACY_MOTOR_HOOK_COMMANDS.items():
        hooks.setdefault(event, []).append(
            {
                "matcher": matcher,
                "hooks": [
                    {"type": "command", "command": command}
                    for command in sorted(commands)
                ],
            }
        )
    settings = dest / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    before_confirmation = _tree_140a(dest)
    rejected = subprocess.run(
        [
            sys.executable,
            str(Path(ias.__file__).resolve()),
            "--sync",
            "--source",
            str(source),
            "--dest",
            str(dest),
        ],
        cwd=dest,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    assert rejected.returncode != 0
    assert "P9" in rejected.stdout and "--yes" in rejected.stdout
    assert _tree_140a(dest) == before_confirmation
    sync = subprocess.run(
        [
            sys.executable,
            str(Path(ias.__file__).resolve()),
            "--sync",
            "--yes",
            "--source",
            str(source),
            "--dest",
            str(dest),
        ],
        cwd=dest,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    assert sync.returncode == 0, sync.stdout + sync.stderr
    portability = subprocess.run(
        [
            sys.executable,
            str(TEMPLATE_ROOT / "scripts" / "check_claude_settings_portability.py"),
            str(settings),
        ],
        cwd=dest,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    assert portability.returncode == 0, portability.stdout + portability.stderr


@pytest.mark.parametrize("state", ["I", "U", "N"])
@pytest.mark.parametrize("dest_has_map", [True, False])
def test_140a_t4_project_map_is_never_pruned_nor_copied(
    tmp_path, capsys, state, dest_has_map
):
    """T4 (DoD 2): the destination's project-map.json survives in every non-tracked
    state, and a map the MOTOR happens to have is never copied over it (or into a
    destination that has none: it is the destination's own projection).

    Mutation-to-prove: take ``context/project-map.json`` out of DESTINATION_ONLY_FILES
    and the motor's map overwrites / appears; drop the PRUNE_PROTECTED_DIRS filter and
    the destination's map is pruned.
    """
    motor = _motor_140a(tmp_path, with_map=True)
    files = _dest_files_140a()
    if not dest_has_map:
        del files["context/project-map.json"]
    dest = _dest_140a(tmp_path, state, files=files)
    target = dest / ".agent" / "context" / "project-map.json"
    before = target.read_bytes() if dest_has_map else None

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert "MOTOR_MAP" not in (
        target.read_text(encoding="utf-8") if target.exists() else ""
    )
    if dest_has_map:
        assert target.read_bytes() == before
    else:
        assert not target.exists()
    assert (
        "[PLAN] PROTECT context/project-map.json  (destination-only: nunca se copia)"
        in out
    )


@pytest.mark.parametrize("state", ["I", "U", "N"])
@pytest.mark.parametrize(
    "rel",
    [
        "config/destination_profile.json",
        "config/agents.local.json",
        "config/hooks_config.local.json",
        _BAK_NAME_140A,
        "config/anything_else.json",
        "context/notes.md",
    ],
)
def test_140a_t5_whole_config_and_context_class_survives_prune(
    tmp_path, capsys, state, rel
):
    """T5 (DoD 2): the prune protects the CLASS ``config/`` + ``context/``, not a list
    of names: the profile, the documented local overrides, the migration's ``.bak``
    and any file nobody thought of survive, and the plan names them as PROTECT.

    Mutation-to-prove: remove ``config``/``context`` from PRUNE_PROTECTED_DIRS and
    every parametrization goes red (they are pruned).
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, state, extra={rel: "keep me\n"})
    target = dest / ".agent" / rel

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert target.read_text(encoding="utf-8") == "keep me\n"
    assert f"[PLAN] PROTECT {rel}" in out


@pytest.mark.parametrize("state", ["U", "N"])
def test_140a_t6_control_unknown_residue_outside_the_class_is_still_pruned(
    tmp_path, capsys, state
):
    """T6 (control for T5): the class protection must not turn the prune off. A
    residue outside ``config/``/``context/`` is still removed (also with no ``.git``)
    while a file inside the class survives in the SAME run.

    Mutation-to-prove: widen PRUNE_PROTECTED_DIRS to cover the whole ``.agent/`` and
    the first assert goes red.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(
        tmp_path, state, extra={"stale_tool.py": "x\n", "rules/old.md": "y\n"}
    )

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert not (dest / ".agent" / "stale_tool.py").exists()
    assert not (dest / ".agent" / "rules").exists()
    assert (dest / ".agent" / "config" / "destination_profile.json").exists()
    assert "[PLAN] PRUNE   stale_tool.py" in out


def test_140a_t7_ancestor_directory_missing_in_the_source_does_not_drag_protected(
    tmp_path,
):
    """T7: when the motor ships NO ``context/`` at all, the directory itself is a
    residue and ``compact_paths`` would collapse everything under it into ONE entry
    (the 053f trap). The class filter runs before compaction, so neither the
    directory nor the file is a prune candidate, and the file is reported protected.

    Mutation-to-prove: delete the class filter (or move it after ``compact_paths``)
    and ``context`` shows up in the residues.
    """
    motor = _motor_140a(tmp_path, with_context_dir=False)
    dest = _dest_140a(tmp_path, "U")
    assert not (motor / "context").exists()
    protected: list[Path] = []

    residues = ias.detect_destination_residues(
        motor, dest / ".agent", protected_out=protected
    )

    assert not [r for r in residues if r.parts[0] in ("config", "context")]
    assert Path("context/project-map.json") in protected
    assert Path("config/destination_profile.json") in protected


@pytest.mark.parametrize("mode", ["git_not_on_path", "ls_files_fails"])
def test_140a_t8_git_not_determinable_prunes_nothing_and_the_plan_says_so(
    tmp_path, capsys, monkeypatch, mode
):
    """T8: git missing from PATH, or ``git ls-files`` failing on a corrupt index, is
    the WOT-2026-003d fail-safe: nothing is pruned, the protected files are intact,
    and (new) the plan carries a NOTE instead of only a warning line.

    Mutation-to-prove: let a failing git status fall through to "prune everything"
    and ``stale_tool.py`` disappears.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U", extra={"stale_tool.py": "x\n"})
    before = _tree_140a(dest / ".agent")
    if mode == "git_not_on_path":
        monkeypatch.setattr(ias, "_git_tracked_relpaths", lambda *_a: None)
    else:
        (dest / ".git" / "index").write_bytes(b"garbage, not a git index")

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert "cannot determine git-tracked status" in out
    assert "[PLAN] NOTE" in out
    assert "PRUNE=0" in out
    after = _tree_140a(dest / ".agent")
    for rel in before:
        if rel.startswith(("config/", "context/")) or rel == "stale_tool.py":
            assert after[rel] == before[rel], rel


def test_140a_t9_dry_run_lists_every_action_by_name_and_touches_nothing(
    tmp_path, capsys
):
    """T9: the dry-run names each COPY / UPDATE / PROTECT / PRUNE in the fixed
    format (it used to print only a count) and leaves every byte of the destination
    as it was. The expected lines are literal on purpose: the format is a contract.

    Mutation-to-prove: go back to printing only the counter and the literals vanish.
    """
    rich_hooks = {**_MOTOR_HOOKS_140A, "hooks": {"stop": {"mode": "strict"}}}
    motor = _motor_140a(tmp_path, with_context_dir=False)
    dest = _dest_140a(
        tmp_path,
        "U",
        files={
            "config/agents.json": _jdump(
                {**_MOTOR_AGENTS_140A, "active_profile": "host-project", "x": 1}
            ),
            "config/hooks_config.json": _jdump(rich_hooks),
            "context/project-map.json": json.dumps({"MARK": "DEST_MAP"}),
        },
        extra={"stale_tool.py": "x\n"},
    )
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=True)

    assert rc == 0, out
    assert _plan_lines_140a(out) == [
        "[PLAN] COPY    .version_manifest.json  (el destino no lo tiene)",
        "[PLAN] PROTECT config/agents.json  (no-clobber: propiedad del destino)",
        "[PLAN] PROTECT context/project-map.json  "
        "(class config/context: residuo no podado)",
        "[PLAN] PRUNE   stale_tool.py  (residuo sin seguimiento git)",
        "[PLAN] UPDATE  config/hooks_config.json  "
        "(difiere; backup -> runtime/sync_backups/<ts>/config/hooks_config.json)",
        "[PLAN] summary: COPY=1 UPDATE=1 PROTECT=2 PRUNE=1 SAME=0 FLIP=0",
    ]
    assert _tree_140a(dest) == before


def _cli_sync_140a(motor_agent: Path, dest: Path, *extra: str) -> tuple[int, str]:
    """Run the REAL entry point (``python scripts/install_agent_system.py``) against a
    synthetic motor and a tmp destination: the production path, not an imported call."""
    env = dict(os.environ)
    env.pop("AGENT_PROJECT_ROOT", None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(ias.__file__).resolve()),
            "--sync",
            "--yes",
            "--allow-motor-repoint",
            "--source",
            str(motor_agent.parent),
            "--dest",
            str(dest),
            *extra,
        ],
        cwd=str(dest.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _cli_sync_140a_no_override(
    motor_agent: Path, dest: Path, *extra: str
) -> tuple[int, str]:
    """Production sync path without the repoint override, for P10 coverage."""
    env = dict(os.environ)
    env.pop("AGENT_PROJECT_ROOT", None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(ias.__file__).resolve()),
            "--sync",
            "--yes",
            "--source",
            str(motor_agent.parent),
            "--dest",
            str(dest),
            *extra,
        ],
        cwd=str(dest.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _cli_install_155a(motor_root: Path, dest: Path, *extra: str) -> tuple[int, str]:
    """Run the real install entry point against a temporary engine-dev motor."""
    env = dict(os.environ)
    env.pop("AGENT_PROJECT_ROOT", None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(ias.__file__).resolve()),
            "--install",
            "--allow-motor-repoint",
            "--source",
            str(motor_root),
            "--dest",
            str(dest),
            *extra,
        ],
        cwd=str(dest.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _cli_source_155a(source: Path, dest: Path, *extra: str) -> tuple[int, str]:
    """Run the real sync entry point without the repoint override or --yes."""
    env = dict(os.environ)
    env.pop("AGENT_PROJECT_ROOT", None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(ias.__file__).resolve()),
            "--sync",
            "--source",
            str(source),
            "--dest",
            str(dest),
            *extra,
        ],
        cwd=str(dest.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def test_155a_cli_install_p9_requires_yes_and_yes_creates_destination(tmp_path):
    """Production install wires P9: omitted --yes writes nothing; --yes succeeds."""
    motor_agent = _motor_140a(tmp_path)
    source = motor_agent.parent
    no_yes_dest = tmp_path / "install-no-yes"
    rc, out = _cli_install_155a(source, no_yes_dest)
    assert rc != 0, out
    assert "P9" in out
    assert not no_yes_dest.exists()

    yes_dest = tmp_path / "install-yes"
    rc, out = _cli_install_155a(source, yes_dest, "--yes")
    assert rc == 0, out
    assert (yes_dest / ".agent").is_dir()


def test_155a_cli_p10_rejects_mismatched_link_without_writing(tmp_path):
    """Production main invokes P10 before a mismatched-link sync can write."""
    motor_agent = _motor_140a(tmp_path)
    source = motor_agent.parent
    dest = _dest_140a(tmp_path, "U", name="p10-mismatch")
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.write_text(
        json.dumps({"motor_root": str(tmp_path / "different-motor")}),
        encoding="utf-8",
    )
    before = _tree_140a(dest)
    rc, out = _cli_source_155a(source, dest)
    assert rc == 1, out
    assert "P10" in out
    assert _tree_140a(dest) == before


def test_155a_cli_p10_rejects_unlinked_secondary_worktree(tmp_path):
    """Production main applies rule (c) when the link was never created."""
    primary = tmp_path / "primary"
    primary.mkdir()
    _git_140a(primary, "init", "-q", "-b", "main")
    (primary / ".agent").mkdir()
    (primary / ".agent" / "agent_controller.py").write_text("# stub\n")
    _git_140a(primary, "add", ".agent/agent_controller.py")
    _git_140a(primary, "commit", "-qm", "seed")
    secondary = tmp_path / "secondary"
    _git_140a(primary, "worktree", "add", "-q", "-b", "topic", str(secondary))
    dest = _dest_140a(tmp_path, "U", name="p10-secondary")
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    # ``_dest_140a(..., "U")`` intentionally creates the destination config
    # directory without a motor link: this is the link-absent branch, not a
    # cleanup of a pre-existing link.
    assert not link.exists()
    before = _tree_140a(dest)
    rc, out = _cli_source_155a(secondary, dest)
    assert rc == 1, out
    assert "P10" in out
    assert _tree_140a(dest) == before


def test_155a_cli_p10_allows_matching_link(tmp_path):
    """Production main permits a source that exactly matches destination ownership."""
    motor_agent = _motor_140a(tmp_path)
    source = motor_agent.parent
    dest = _dest_140a(tmp_path, "U", name="p10-match")
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.write_text(json.dumps({"motor_root": str(source)}), encoding="utf-8")
    rc, out = _cli_source_155a(source, dest, "--yes")
    assert rc == 0, out


def test_155a_140a_cli_helper_without_override_exercises_p10(tmp_path):
    """The legacy CLI helper also has a no-override production-path variant."""
    motor_agent = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U", name="p10-helper")
    (dest / _LINK_REL_126A).write_text(
        json.dumps({"motor_root": str(tmp_path / "different-motor")}),
        encoding="utf-8",
    )
    rc, out = _cli_sync_140a_no_override(motor_agent, dest)
    assert rc == 1, out
    assert "P10" in out


@pytest.mark.parametrize("raw", [b"{ NOT JSON", b'{"motor_root": 123}', b"", b"[]"])
def test_155a_cli_p10_rejects_existing_unreadable_link_without_writing(tmp_path, raw):
    """An existing unreadable link is not treated as a missing link."""
    motor_agent = _motor_140a(tmp_path)
    source = motor_agent.parent
    _git_140a(source, "init", "-q", "-b", "main")
    _git_140a(source, "add", ".")
    _git_140a(source, "commit", "-qm", "seed")
    dest = _dest_140a(tmp_path, "U", name="p10-unreadable")
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.write_bytes(raw)
    before = _tree_140a(dest)

    rc, out = _cli_source_155a(source, dest, "--yes")

    assert rc == 1, out
    assert "P10" in out
    assert _tree_140a(dest) == before


def test_155a_primary_probe_fail_closes_when_git_is_missing(tmp_path, monkeypatch):
    """A missing git executable becomes a self-service P10, not a traceback."""
    source = tmp_path / "source"
    source.mkdir()

    def missing_git(*_args, **_kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(ias.subprocess, "run", missing_git)
    assert not ias._is_primary_git_checkout(source)
    assert "P10" in ias._source_repoint_problem(source, tmp_path / "dest", False)


def test_155a_source_resolve_oserror_fails_closed(monkeypatch, tmp_path):
    """An OSError during path resolution produces P10 and never repoints."""
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({"motor_root": str(source)}), encoding="utf-8")

    def broken_resolve(_path):
        raise OSError("resolve failed")

    monkeypatch.setattr(ias, "_normalized_source_path", broken_resolve)
    message = ias._source_repoint_problem(source, dest, False)
    assert message is not None and "P10" in message
    assert "no se pudieron resolver" in message


def test_155a_normalized_source_path_strips_windows_extended_prefix(tmp_path):
    """The long-path spelling owns the same motor, never a false P10 repoint."""
    source = tmp_path / "motor"
    source.mkdir()
    plain = source.resolve()
    extended = Path("\\\\?\\" + str(plain))
    legacy_spelling = Path("\\" + "?\\" + str(plain))

    assert ias._normalized_source_path(extended) == ias._normalized_source_path(plain)
    assert ias._normalized_source_path(legacy_spelling) == ias._normalized_source_path(
        plain
    )


def test_155a_normalized_source_path_keeps_non_extended_control_prefix(tmp_path):
    """Only the Windows extended prefix is removed; ordinary names stay distinct."""
    source = tmp_path / "motor"
    source.mkdir()
    assert ias._normalized_source_path(source) != ias._normalized_source_path(
        tmp_path / "other-motor"
    )


_AUX_PREFIXES_140A = (
    "config/motor_destination_link.json",
    "config/destination_context.json",
    "audits/",
    "runtime/",
)


def test_140a_t10_dry_run_plan_equals_real_plan_and_real_effect_equals_plan(tmp_path):
    """T10 (DoD 3), PRODUCTION PATH: through the real CLI, the ``[PLAN]`` block of the
    dry-run is identical to the real run on a twin fixture, and what the real run
    changes under ``.agent/`` is EXACTLY the COPY + UPDATE + PRUNE set of that plan
    (apart from the files the auxiliary steps write: link, bootstrap context, runtime).
    The fixture's agents.json says ``engine-dev``, so the profile FLIP is announced and
    its effect (the only change to that file) is part of the same equality.

    Mutation-to-prove: make the real pass ignore PROTECT (or write something the plan
    does not list) and the second assert goes red; change the plan classifier only
    and the first one does.
    """
    motor = _motor_140a(tmp_path, with_map=True)
    rich = _jdump({**_MOTOR_HOOKS_140A, "hooks": {"stop": {"mode": "strict"}}})
    extra = {"stale_tool.py": "x\n"}
    files = _dest_files_140a()
    files["config/hooks_config.json"] = rich
    files["config/agents.json"] = _jdump(
        {**json.loads(files["config/agents.json"]), "active_profile": "engine-dev"}
    )
    dry_dest = _dest_140a(tmp_path, "U", files=files, name="dry", extra=extra)
    real_dest = _dest_140a(tmp_path, "U", files=files, name="real", extra=extra)
    before = _tree_140a(real_dest / ".agent")
    dry_before = _tree_140a(dry_dest)

    rc_dry, out_dry = _cli_sync_140a(motor, dry_dest, "--dry-run")
    rc_real, out_real = _cli_sync_140a(motor, real_dest)

    assert (rc_dry, rc_real) == (0, 0), (out_dry, out_real)
    plan_dry, plan_real = _plan_lines_140a(out_dry), _plan_lines_140a(out_real)
    assert plan_dry == plan_real
    assert any(
        ln.startswith("[PLAN] UPDATE  config/hooks_config.json") for ln in plan_real
    )
    assert any(ln.startswith("[PLAN] FLIP    config/agents.json") for ln in plan_real)
    planned = {
        ln.split()[2]
        for ln in plan_real
        if ln.split()[1] in ("COPY", "UPDATE", "PRUNE", "FLIP")
    }
    after = _tree_140a(real_dest / ".agent")
    changed = {
        rel
        for rel in set(before) | set(after)
        if before.get(rel) != after.get(rel) and not rel.startswith(_AUX_PREFIXES_140A)
    }
    assert changed == planned
    assert _tree_140a(dry_dest) == dry_before
    map_text = (real_dest / ".agent/context/project-map.json").read_text(
        encoding="utf-8"
    )
    assert "MOTOR_MAP" not in map_text


def test_140a_t11_invalid_hooks_in_the_source_aborts_before_touching_anything(
    tmp_path, capsys
):
    """T11 (MAJOR 4): a motor hooks_config.json that fails the integrity check makes
    the sync stop at PREFLIGHT with rc=1 and a destination that is byte-identical
    (before: it copied, pruned and only then exited 1). The dry-run predicts it too.
    Control: with a valid hooks file the same kind of destination syncs (rc 0).

    Mutation-to-prove: remove the preflight call and the destination is modified
    (agents/hooks overwritten, residue pruned) while rc=1 still comes back.
    """
    bad_motor = _motor_140a(tmp_path, hooks={"enabled": True})
    dest = _dest_140a(tmp_path, "U", extra={"stale_tool.py": "x\n"})
    before = _tree_140a(dest)

    rc, out = _sync_140a(bad_motor, dest, capsys)
    rc_dry, out_dry = _sync_140a(bad_motor, dest, capsys, dry_run=True)

    assert rc == 1 and rc_dry == 1
    assert "[PREFLIGHT] FAIL P2" in out and "missing required field: version" in out
    assert "[PREFLIGHT] FAIL P2" in out_dry
    assert _tree_140a(dest) == before
    assert not (dest / ".claude").exists()
    assert not (dest / ".agent" / "runtime" / "sync_backups").exists()

    good_motor = _motor_140a(tmp_path / "good")
    twin = _dest_140a(tmp_path, "U", name="twin", extra={"stale_tool.py": "x\n"})
    rc_ok, out_ok = _sync_140a(good_motor, twin, capsys)
    assert rc_ok == 0, out_ok


def test_140a_t12_hooks_update_is_backed_up_and_warns_only_when_content_is_lost(
    tmp_path, capsys
):
    """T12 (condition 2): replacing hooks_config.json saves the original under
    ``runtime/sync_backups/<ts>/``; a destination file with keys beyond the motor
    stub (the Unificar_recibos case) also gets a one-line [WARN] naming them and the
    backup path; an identical file gets neither UPDATE nor backup; a file that only
    differs in bytes (no extra keys) is updated without the WARN.

    Mutation-to-prove: skip ``backup.save`` and the first backup assert fails; drop
    the WARN and the literal is missing.
    """
    motor = _motor_140a(tmp_path)

    rich = {**_MOTOR_HOOKS_140A, "hooks": {"stop": {"mode": "strict"}}, "logging": {}}
    d_rich = _dest_140a(
        tmp_path, "U", name="rich", extra={"config/hooks_config.json": _jdump(rich)}
    )
    original = (d_rich / ".agent/config/hooks_config.json").read_bytes()
    rc, out = _sync_140a(motor, d_rich, capsys)
    assert rc == 0, out
    replaced = (d_rich / ".agent/config/hooks_config.json").read_text(encoding="utf-8")
    assert replaced == _jdump(_MOTOR_HOOKS_140A)
    saved = list(
        (d_rich / ".agent/runtime/sync_backups").glob("*/config/hooks_config.json")
    )
    assert len(saved) == 1 and saved[0].read_bytes() == original
    assert (
        "[WARN] config/hooks_config.json: el reemplazo pierde claves del destino fuera "
        "del stub del motor: hooks,logging; backup -> "
        "runtime/sync_backups/<ts>/config/hooks_config.json"
    ) in out

    d_same = _dest_140a(tmp_path, "U", name="same")
    rc, out = _sync_140a(motor, d_same, capsys)
    assert rc == 0, out
    assert "config/hooks_config.json" not in "".join(_plan_lines_140a(out))
    assert not (d_same / ".agent/runtime/sync_backups").exists()

    # Same keys, different bytes (a trailing blank line), whatever the platform's
    # newline convention made of the motor's own file.
    d_bytes = _dest_140a(tmp_path, "U", name="bytes")
    motor_bytes = (motor / "config/hooks_config.json").read_bytes()
    (d_bytes / ".agent/config/hooks_config.json").write_bytes(motor_bytes + b"\n")
    rc, out = _sync_140a(motor, d_bytes, capsys)
    assert rc == 0, out
    assert "[PLAN] UPDATE  config/hooks_config.json" in out
    assert "[WARN] config/hooks_config.json" not in out
    assert len(list((d_bytes / ".agent/runtime/sync_backups").glob("*/config/*"))) == 1


def test_140a_t12b_backup_retention_keeps_ten_and_only_touches_its_own_stamps(
    tmp_path, capsys
):
    """T12/C3: with 12 old backup sets plus a foreign directory already under
    ``runtime/sync_backups``, a sync that makes a new backup leaves the newest 10
    stamps and never touches the foreign directory.

    Mutation-to-prove: no retention -> 13 stamps; retention without the stamp-name
    check -> the foreign ``notes`` directory is deleted.
    """
    motor = _motor_140a(tmp_path)
    rich = _jdump({**_MOTOR_HOOKS_140A, "extra": 1})
    dest = _dest_140a(tmp_path, "U", extra={"config/hooks_config.json": rich})
    root = dest / ".agent" / "runtime" / "sync_backups"
    for n in range(1, 13):
        stamp = root / f"20250101T0000{n:02d}Z"
        stamp.mkdir(parents=True)
        (stamp / "marker.txt").write_text("old", encoding="utf-8")
    (root / "notes").mkdir()
    (root / "notes" / "keep.txt").write_text("mine", encoding="utf-8")

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    stamps = sorted(
        p.name for p in root.iterdir() if ias._BACKUP_STAMP_RE.match(p.name)
    )
    assert len(stamps) == 10
    assert stamps[0] == "20250101T000004Z"  # 13 stamps - 10 kept = the 3 oldest gone
    assert (root / "notes" / "keep.txt").read_text(encoding="utf-8") == "mine"


def _make_dir_link_140a(link: Path, target: Path) -> bool:
    """Create ``link`` -> ``target`` as a symlink, or a junction on Windows."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0
    return False


def test_140a_c3_retention_refuses_a_candidate_outside_the_backup_root(tmp_path):
    """C3: ``remove_backup_dir`` deletes only a stamp directory that resolves to a
    direct child of the backup root. A stamp-named directory OUTSIDE the root, a
    non-stamp name, and a plain file are all refused and left in place.

    Mutation-to-prove: drop the resolved-parent containment check and the outside
    directory is deleted (first assert).
    """
    root = tmp_path / "agent" / "runtime" / "sync_backups"
    root.mkdir(parents=True)
    outside = tmp_path / "20250101T000000Z"
    outside.mkdir()
    (outside / "precious.txt").write_text("x", encoding="utf-8")
    foreign = root / "notes"
    foreign.mkdir()
    afile = root / "20250102T000000Z"
    afile.write_text("not a directory", encoding="utf-8")

    assert ias.remove_backup_dir(root, outside) is False
    assert (outside / "precious.txt").exists()
    assert ias.remove_backup_dir(root, foreign) is False and foreign.exists()
    assert ias.remove_backup_dir(root, afile) is False and afile.exists()

    inside = root / "20250103T000000Z"
    inside.mkdir()
    assert ias.remove_backup_dir(root, inside) is True
    assert not inside.exists()


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_140a_c3_retention_never_follows_a_link_out_of_the_backup_root(
    tmp_path, monkeypatch, kind
):
    """C3: a stamp-named link (symlink or junction) inside the backup root that
    points OUTSIDE it is never followed: ``apply_retention`` leaves the target's
    contents alone even when it is asked to keep zero stamps.

    WOT-2026-148a (H3): the outside file alone proved nothing -- ``shutil.rmtree``
    itself refuses a link (``OSError``, swallowed by ``remove_backup_dir``), so the
    file survived even with the guards deleted. ``rmtree`` is now spied: the link must
    never even REACH it, only the real stamp does.

    Mutation-to-prove: delete the ``is_link_like(candidate)`` / resolved-parent checks
    in ``remove_backup_dir`` and ``calls`` contains the link (the outside file still
    survives; that is exactly why it is not the assertion).
    """
    agent = tmp_path / "agent"
    root = agent / "runtime" / "sync_backups"
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("x", encoding="utf-8")
    link = root / "20250101T000000Z"
    _make_link_148a(kind, link, outside)
    real = root / "20250102T000000Z"
    real.mkdir()
    (real / "marker.txt").write_text("old", encoding="utf-8")
    calls: list[Path] = []
    real_rmtree = shutil.rmtree

    def spy(path, *args, **kwargs):
        calls.append(Path(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", spy)

    removed = ias.SyncBackup(agent).apply_retention(keep=0)

    assert calls == [real]
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "x"
    assert real not in [p for p in root.iterdir()]  # the real stamp was removed
    assert removed == [real]


def test_140a_t13_divergence_warning_is_fixed_format_sorted_and_never_merges(
    tmp_path, capsys
):
    """T13: a protected agents.json that differs from the motor gets ONE fixed-format
    [WARN] (schema_version, keys only in the motor / only in the destination /
    different, both sha256[:12]) plus the [HINT] with the adoption command; the file
    stays byte-identical. An unreadable file is still protected and says so; one that
    only differs in ``active_profile`` / ``_migrations`` / ``_note`` stays silent.

    Mutation-to-prove: drop the warning and the literal is missing; let it merge and
    the bytes assert fails.
    """
    motor = _motor_140a(tmp_path)
    stale = {
        "schema_version": "1.2",
        "active_profile": "host-project",
        "content_role_mapping": {"a": 1},
        "backends": {"old": {}},
    }
    dest = _dest_140a(tmp_path, "U", extra={"config/agents.json": _jdump(stale)})
    target = dest / ".agent/config/agents.json"
    before = target.read_bytes()
    sha_dest = hashlib.sha256(before).hexdigest()[:12]
    sha_motor = hashlib.sha256((motor / "config/agents.json").read_bytes()).hexdigest()[
        :12
    ]

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert target.read_bytes() == before
    assert (
        "[WARN] config/agents.json: PROTEGIDO (propiedad del destino, no se sobrescribe)"
        " | schema_version destino=1.2 motor=1.4"
        " | claves solo en motor: ensemble_profiles,role_mapping"
        " | claves solo en destino: content_role_mapping"
        " | claves distintas: backends,schema_version"
        f" | sha256[:12] destino={sha_dest} motor={sha_motor}"
    ) in out
    hint = next(ln for ln in out.splitlines() if ln.startswith("[HINT]"))
    assert f"AGENT_PROJECT_ROOT={dest.as_posix()}" in hint
    assert "agents_config.py --migrate --dry-run" in hint
    assert "--project-root" not in hint

    # More than 8 names: capped, sorted, with the remainder counted.
    wide = {**_MOTOR_AGENTS_140A, **{f"k{n:02d}": n for n in range(10)}}
    motor_wide = _motor_140a(tmp_path / "wide", agents=wide)
    dest_wide = _dest_140a(
        tmp_path,
        "U",
        name="wide",
        extra={"config/agents.json": _jdump(_MOTOR_AGENTS_140A)},
    )
    rc, out = _sync_140a(motor_wide, dest_wide, capsys)
    assert rc == 0, out
    assert "claves solo en motor: k00,k01,k02,k03,k04,k05,k06,k07 (+2)" in out

    # Unreadable destination file: protected, and the warning says why.
    dest_bad = _dest_140a(
        tmp_path, "U", name="bad", extra={"config/agents.json": "{not json"}
    )
    rc, out = _sync_140a(motor, dest_bad, capsys)
    assert rc == 0, out
    assert (dest_bad / ".agent/config/agents.json").read_text(
        encoding="utf-8"
    ) == "{not json"
    assert "[WARN] config/agents.json: PROTEGIDO pero ilegible como JSON:" in out

    # Only the ignored keys differ: no warning at all.
    quiet = {**_MOTOR_AGENTS_140A, "active_profile": "host-project", "_note": "mine"}
    dest_quiet = _dest_140a(
        tmp_path, "U", name="quiet", extra={"config/agents.json": _jdump(quiet)}
    )
    rc, out = _sync_140a(motor, dest_quiet, capsys)
    assert rc == 0, out
    assert "[WARN] config/agents.json" not in out and "[HINT]" not in out


def test_140a_t14_fresh_install_deposits_the_seed_but_not_the_destination_files(
    tmp_path,
):
    """T14 (DoD 5 + condition 4): a fresh ``--install`` still receives agents.json
    (flipped to host-project) and hooks_config.json, but NEVER the motor's
    project-map.json or destination_profile.json, and makes no backup noise.

    Mutation-to-prove: take either file out of DESTINATION_ONLY_FILES and it is
    deposited; make the no-clobber refuse an absent target and agents.json is missing.
    """
    motor = _motor_140a(tmp_path, with_map=True, with_profile=True)
    for name in ("agents.local.json", "hooks_config.local.json"):
        (motor / "config" / name).write_text("{}", encoding="utf-8")
    # The real manifest does not allowlist these three today; a FUTURE one might, and
    # the never-copy policy must hold on its own (otherwise the mutation test is vacuous).
    extra_entries = [
        ".agent/config/destination_profile.json",
        ".agent/config/agents.local.json",
        ".agent/config/hooks_config.local.json",
    ]
    (motor.parent / "MANIFEST.workspace").write_text(
        "\n".join([_MANIFEST_140A, *extra_entries, ""]), encoding="utf-8"
    )
    fresh_agent = tmp_path / "fresh" / ".agent"

    rc = ias.install_agent_system(motor, fresh_agent)

    assert rc == 0
    seeded = json.loads(
        (fresh_agent / "config/agents.json").read_text(encoding="utf-8")
    )
    assert seeded["active_profile"] == "host-project"
    assert (fresh_agent / "config/hooks_config.json").is_file()
    assert not (fresh_agent / "context/project-map.json").exists()
    assert not (fresh_agent / "config/destination_profile.json").exists()
    assert not (fresh_agent / "config/agents.local.json").exists()
    assert not (fresh_agent / "config/hooks_config.local.json").exists()
    assert not (fresh_agent / "runtime/sync_backups").exists()


def test_140a_t15_the_real_manifest_still_allowlists_the_protected_files():
    """T15: the premise behind T1/T4. If ``config/agents.json`` or
    ``context/project-map.json`` ever left MANIFEST.workspace, those tests would pass
    vacuously (nothing would be copied, so nothing could be clobbered).
    """
    allowlist = ias.read_manifest_allowlist(ias.TEMPLATE_ROOT)

    assert ".agent/config/agents.json" in allowlist
    assert ".agent/config/hooks_config.json" in allowlist
    assert ".agent/context/project-map.json" in allowlist
    for rel in ias.DESTINATION_NOCLOBBER_FILES | ias.DESTINATION_ONLY_FILES:
        assert rel.split("/", 1)[0] in ias.PRUNE_PROTECTED_DIRS, rel


# ---------------------------------------------------------------------------
# WOT-2026-140a, ronda de revision independiente (Codex): enlaces/junctions en la
# cadena de backups, mayusculas en la clase protegida, conflictos de tipo, orden de la
# poda, orden numerico de los sellos y limpieza del temporal del flip.
# ---------------------------------------------------------------------------


def _backup_planning_dest_140a(tmp_path: Path, name: str = "dest") -> Path:
    """Destination whose hooks_config.json differs from the motor's, so the plan
    contains a BACKUP_ON_UPDATE write and the backup chain matters."""
    rich = _jdump({**_MOTOR_HOOKS_140A, "extra": 1})
    return _dest_140a(
        tmp_path, "U", name=name, extra={"config/hooks_config.json": rich}
    )


def _junction_to_outside_140a(link: Path, tmp_path: Path) -> Path:
    """``link`` -> a directory OUTSIDE the destination holding stamp-named dirs with
    precious files. Skips the test where neither symlinks nor junctions can be made."""
    outside = tmp_path / "outside_backups"
    for stamp in ("20250101T000000Z", "20250102T000000Z"):
        (outside / stamp).mkdir(parents=True)
        (outside / stamp / "precious.txt").write_text("keep", encoding="utf-8")
    link.parent.mkdir(parents=True, exist_ok=True)
    if not _make_dir_link_140a(link, outside):
        pytest.skip("cannot create a directory symlink or junction here")
    return outside


@pytest.mark.parametrize("dry_run", [False, True])
def test_140a_b1_junctioned_backup_root_is_refused_by_the_preflight(
    tmp_path, capsys, dry_run
):
    """Codex BLOCKER 1: ``runtime/sync_backups`` as a junction/symlink to a directory
    outside the destination (which holds stamp-named directories) must stop the sync at
    PREFLIGHT, real or dry-run, with the destination and the external directory
    byte-identical. ``Path.is_symlink`` is False for a junction, and the resolved-parent
    containment check passes when the ROOT itself is the link, so retention would have
    deleted the external stamps.

    Mutation-to-prove: make ``SyncBackup.chain_problem`` return None (or drop the
    ``is_link_like`` test) and the sync proceeds, rc=0.
    """
    motor = _motor_140a(tmp_path)
    dest = _backup_planning_dest_140a(tmp_path)
    outside = _junction_to_outside_140a(
        dest / ".agent" / "runtime" / "sync_backups", tmp_path
    )
    before_dest, before_out = _tree_140a(dest), _tree_140a(outside)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert rc == 1, out
    assert (
        "[PREFLIGHT] FAIL P4: runtime/sync_backups existe y no es un directorio real"
        in out
    )
    assert _tree_140a(outside) == before_out
    assert _tree_140a(dest) == before_dest


def test_140a_c3_retention_refuses_a_junctioned_backup_root(tmp_path):
    """Codex BLOCKER 1, second layer: even called directly, retention and
    ``remove_backup_dir`` do nothing when the ROOT is a link, because every stamp then
    "resolves to a child of the (resolved) root" and the containment test alone passes.

    Mutation-to-prove: take ``is_link_like(root)`` out of ``remove_backup_dir`` and
    the direct call deletes the external stamp.
    """
    agent = tmp_path / "agent"
    root = agent / "runtime" / "sync_backups"
    outside = _junction_to_outside_140a(root, tmp_path)

    assert ias.remove_backup_dir(root, root / "20250101T000000Z") is False
    assert ias.SyncBackup(agent).chain_problem() is not None
    assert ias.SyncBackup(agent).apply_retention(keep=0) == []
    assert (outside / "20250101T000000Z" / "precious.txt").is_file()
    assert (outside / "20250102T000000Z" / "precious.txt").is_file()


def test_140a_b2_class_protection_ignores_the_case_of_the_directory(tmp_path):
    """Codex BLOCKER 2: NTFS resolves ``Config`` and ``config`` to the same directory,
    so a destination file under ``.agent/Config/`` or ``.agent/Context/`` is part of
    the class. Checked at the residue level (where the prune list is decided) and
    through a real sync.

    Mutation-to-prove: compare ``r.parts[0]`` without ``.lower()`` and both files are
    pruned.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(
        tmp_path,
        "U",
        files={
            "Config/private.local.json": "keep\n",
            "Context/notes.md": "keep\n",
            "stale_tool.py": "x\n",
        },
    )
    protected: list[Path] = []
    residues = ias.detect_destination_residues(
        motor, dest / ".agent", protected_out=protected
    )
    assert Path("Config/private.local.json") in protected
    assert Path("Context/notes.md") in protected
    assert not [r for r in residues if r.parts[0].lower() in ("config", "context")]

    rc = ias.sync_agent_system(motor, dest / ".agent")

    assert rc == 0
    assert (dest / ".agent" / "Config" / "private.local.json").read_text(
        encoding="utf-8"
    ) == "keep\n"
    assert (dest / ".agent" / "Context" / "notes.md").read_text(
        encoding="utf-8"
    ) == "keep\n"
    assert not (dest / ".agent" / "stale_tool.py").exists()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "kind",
    [
        "config_is_a_file",
        "target_is_a_directory",
        "target_is_a_junction",
        "context_is_a_link",
        "link_file_is_a_directory",
        "gitignore_is_a_directory",
    ],
)
def test_140a_b3_type_conflicts_and_links_on_a_write_path_stop_at_preflight(
    tmp_path, capsys, kind, dry_run
):
    """Codex MAJOR 3: a planned write that would land on a file where a directory is
    expected, on a directory where a file is expected (a plain one OR a symlink/junction
    standing exactly on the target), through a symlink/junction in ``config/`` /
    ``context/``, or on a file the auxiliary steps always write (the motor link, the
    destination ``.gitignore``) fails PREFLIGHT P4 (rc=1) with nothing modified.
    Before, the copy raised half-way (Codex round 2 probed PermissionError after
    ``.version_manifest.json``, hooks and ``.gitignore`` had already changed).

    Mutation-to-prove: make ``_write_target_problems`` return ``[]`` and every case
    leaves preflight (rc != 1 or a modified tree); drop the ``is_link_like`` exclusion
    on the target and only the junction-on-target case would have been missed before.
    """
    motor = _motor_140a(tmp_path)
    outside_files: dict[str, str] = {}
    if kind == "config_is_a_file":
        dest = _dest_140a(tmp_path, "U", files={"config": "i am a file\n"})
    elif kind == "target_is_a_directory":
        dest = _dest_140a(
            tmp_path, "U", files={"config/hooks_config.json/inner.txt": "x\n"}
        )
    elif kind == "link_file_is_a_directory":
        dest = _dest_140a(
            tmp_path, "U", files={"config/motor_destination_link.json/inner.txt": "x"}
        )
    elif kind == "gitignore_is_a_directory":
        dest = _dest_140a(tmp_path, "N")
        (dest / ".gitignore").mkdir()
        (dest / ".gitignore" / "inner.txt").write_text("x", encoding="utf-8")
    else:
        files = _dest_files_140a()
        link_rel = (
            "context" if kind == "context_is_a_link" else "config/hooks_config.json"
        )
        if kind == "target_is_a_junction":
            del files["config/hooks_config.json"]
        dest = _dest_140a(tmp_path, "U", files=files)
        outside = tmp_path / "outside_ctx"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        link = dest / ".agent" / link_rel
        if kind == "context_is_a_link":
            shutil.rmtree(link)
        if not _make_dir_link_140a(link, outside):
            pytest.skip("cannot create a directory symlink or junction here")
        outside_files = _tree_140a(outside)
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P4" in out
    assert _tree_140a(dest) == before
    if outside_files:
        assert _tree_140a(tmp_path / "outside_ctx") == outside_files


def _make_file_link_140a(link: Path, target: Path) -> bool:
    """Create ``link`` -> ``target`` as a FILE symlink (may need a privilege on Windows)."""
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        return False
    return True


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "kind",
    [
        "gitignore_symlink_out",
        "claude_junction_out",
        "link_file_dangling",
        "project_md_is_a_directory",
        "repomix_is_a_directory",
    ],
)
def test_140a_b7_auxiliary_targets_fail_at_preflight_not_half_way(
    tmp_path, capsys, kind, dry_run
):
    """Codex round 3: the files the auxiliary steps (re)write -- ``.gitignore``,
    ``.claude/settings.json``, the motor link, ``PROJECT.md`` (when a ticket prefix is
    given) and ``repomix.config.json`` -- are part of the P4 write set. A symlink or
    junction that leaves the destination (or dangles), or a directory standing on the
    file, stops the sync at preflight with rc=1, the destination byte-identical and the
    external target untouched. Probed before the fix: the external file was rewritten,
    ``settings.json`` was created outside the destination, or the sync died half-way
    with ``PermissionError`` / ``FileNotFoundError`` after ``.version_manifest.json``.

    Mutation-to-prove: take the matching target out of ``_collect_write_targets`` (or
    the link-escape test out of ``_one_target_problems``) and its variant is no longer
    refused.
    """
    motor = _motor_140a(tmp_path)
    kwargs: dict[str, object] = {}
    outside = tmp_path / "outside_aux"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    dest = _dest_140a(tmp_path, "N")
    if kind == "gitignore_symlink_out":
        if not _make_file_link_140a(dest / ".gitignore", outside / "keep.txt"):
            pytest.skip("cannot create a file symlink here")
    elif kind == "claude_junction_out":
        if not _make_dir_link_140a(dest / ".claude", outside):
            pytest.skip("cannot create a directory symlink or junction here")
    elif kind == "link_file_dangling":
        (dest / ".agent" / "config").mkdir(exist_ok=True)
        if not _make_file_link_140a(
            dest / ".agent" / "config" / "motor_destination_link.json",
            tmp_path / "does_not_exist.json",
        ):
            pytest.skip("cannot create a file symlink here")
    elif kind == "project_md_is_a_directory":
        (dest / "PROJECT.md").mkdir()
        (dest / "PROJECT.md" / "inner.txt").write_text("x", encoding="utf-8")
        kwargs["ticket_prefix"] = "WOT"
    else:
        templates = motor.parent / "agent_system" / "templates"
        templates.mkdir(parents=True)
        (templates / "repomix.config.json").write_text("{}", encoding="utf-8")
        (dest / "repomix.config.json").mkdir()
        (dest / "repomix.config.json" / "inner.txt").write_text("x", encoding="utf-8")
    before, before_out = _tree_140a(dest), _tree_140a(outside)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run, **kwargs)

    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P4" in out
    assert _tree_140a(dest) == before
    assert _tree_140a(outside) == before_out


def test_140a_b7_control_a_junction_that_stays_inside_the_destination_is_allowed(
    tmp_path, capsys
):
    """Control for b7: refusing every link would block legitimate setups. A ``.claude``
    junction that points at a directory INSIDE the destination is not refused.

    Mutation-to-prove: make ``_escapes_boundary`` return True and this goes red.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "N")
    real = dest / "claude_real"
    real.mkdir()
    if not _make_dir_link_140a(dest / ".claude", real):
        pytest.skip("cannot create a directory symlink or junction here")

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert "[PREFLIGHT] OK" in out


def test_140a_b4_prune_is_the_last_destructive_step(tmp_path, capsys, monkeypatch):
    """Codex MAJOR 5: a host-setup hook that fails (rc != 0) aborts the sync, so the
    prune must not have happened yet. Control: with a hook that succeeds the same
    residue IS pruned.

    Mutation-to-prove: move the prune back before the host-setup call and the residue
    disappears in the failing run.
    """
    motor = _motor_140a(tmp_path)
    failing = _dest_140a(tmp_path, "U", name="failing", extra={"stale_tool.py": "x\n"})
    monkeypatch.setattr(ias, "_maybe_invoke_host_setup", lambda *a, **k: 7)

    rc, out = _sync_140a(motor, failing, capsys)

    assert rc == 7, out
    assert (failing / ".agent" / "stale_tool.py").exists()

    monkeypatch.setattr(ias, "_maybe_invoke_host_setup", lambda *a, **k: 0)
    ok = _dest_140a(tmp_path, "U", name="ok", extra={"stale_tool.py": "x\n"})
    rc, out = _sync_140a(motor, ok, capsys)
    assert rc == 0, out
    assert not (ok / ".agent" / "stale_tool.py").exists()


def test_140a_b5_retention_orders_collision_suffixes_numerically(tmp_path):
    """Codex MINOR: stamps taken in the same UTC second get ``-2``, ``-3``... and
    ``-10`` is newer than ``-9``. A plain string sort puts ``-9`` last, so retention
    would delete the newest backup set and keep an older one.

    Mutation-to-prove: sort by name instead of ``_stamp_sort_key`` and ``-9`` survives.
    """
    agent = tmp_path / "agent"
    root = agent / "runtime" / "sync_backups"
    names = [
        "20250101T000000Z",
        "20250101T000000Z-2",
        "20250101T000000Z-9",
        "20250101T000000Z-10",
    ]
    for name in [*names, "20241231T235959Z"]:
        (root / name).mkdir(parents=True)

    removed = ias.SyncBackup(agent).apply_retention(keep=1)

    assert sorted(p.name for p in root.iterdir()) == ["20250101T000000Z-10"]
    assert len(removed) == 4


def test_140a_b6_a_failed_flip_leaves_no_temp_file_and_the_original_intact(
    tmp_path, capsys, monkeypatch
):
    """Codex MINOR: if the atomic swap of the flipped agents.json fails, the
    ``.sync-tmp`` sibling is removed and the destination file keeps its bytes.

    Mutation-to-prove: drop the ``tmp.unlink`` in the flip's except branch and the
    temp file stays behind.
    """
    agent = tmp_path / "agent"
    (agent / "config").mkdir(parents=True)
    target = agent / "config" / "agents.json"
    target.write_text(
        _jdump({"active_profile": "engine-dev", "k": 1}), encoding="utf-8"
    )
    before = target.read_bytes()

    def boom(*_a, **_k):
        raise OSError("disk says no")

    monkeypatch.setattr(ias.os, "replace", boom)

    ias.flip_profile_in_destination(agent)

    assert "Failed to flip active_profile" in capsys.readouterr().out
    assert target.read_bytes() == before
    assert not (agent / "config" / "agents.json.sync-tmp").exists()


# ---------------------------------------------------------------------------
# WOT-2026-148a: el --sync no poda ni copia a traves de una junction o un enlace
# simbolico. Medido (junction real, `mklink /J`, Python 3.10/3.11/3.12): con
# `.agent/rules` -> un directorio EXTERNO, el prune borraba `rules/extra.txt` fuera del
# destino y la copia sobrescribia/borraba ficheros externos, con rc=0. SEGURIDAD DE LA
# PRUEBA: todo vive bajo `tmp_path`; el objetivo del enlace es OTRO directorio de
# `tmp_path` con ficheros centinela cuyo hash se compara antes y despues.
# Politica H4 (fail-closed, decidida por la coordinadora): cualquier ancestro enlace
# (interno o externo) entre `.agent/` y el objetivo de una entrada del plan se rechaza.
# ---------------------------------------------------------------------------

_LINK_KINDS_148A = ["symlink", "junction"]


def _make_link_148a(kind: str, link: Path, target: Path) -> None:
    """Create ``link`` -> ``target`` as a REAL symlink or a REAL NTFS junction.

    Unlike ``_make_dir_link_140a`` (symlink if it can, else junction) the kind is fixed
    by the caller, so the junction case is exercised even where symlinks are allowed.
    Skips where the kind cannot be made.
    """
    link.parent.mkdir(parents=True, exist_ok=True)
    if kind == "symlink":
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("cannot create a directory symlink here")
        return
    if os.name != "nt":
        pytest.skip("junctions exist only on Windows")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip("cannot create a junction here")
    assert ias.is_link_like(link) and not link.is_symlink()


def _linked_rules_148a(
    tmp_path: Path,
    kind: str,
    *,
    copies: bool,
    residue: bool = True,
    nested: bool = False,
) -> tuple[Path, Path, Path]:
    """Motor shipping ``rules/keep.md`` + destination whose ``.agent/rules`` is a
    ``kind`` link to an outside directory holding ``extra.txt`` (a residue the walk may
    reach through the link) and ``keep.md`` (a file the motor also ships).

    ``copies`` lists ``rules/`` in the manifest, so the plan UPDATEs ``rules/keep.md``
    through the link; without it ``rules/`` is only a source-side name and the sole
    destructive path through the link is the prune. ``residue=False`` leaves no
    ``extra.txt`` outside, so there is nothing to prune and the copy guard alone stands
    between the sync and the external file. ``nested`` makes the motor ship only
    ``rules/sub/f.md`` (a child DIRECTORY the copy must create).
    """
    motor = _motor_140a(tmp_path)
    (motor / "rules").mkdir()
    if nested:
        (motor / "rules" / "sub").mkdir()
        (motor / "rules" / "sub" / "f.md").write_text("from motor\n", encoding="utf-8")
    else:
        (motor / "rules" / "keep.md").write_text("from motor\n", encoding="utf-8")
    if copies:
        manifest = motor.parent / "MANIFEST.workspace"
        manifest.write_text(
            manifest.read_text(encoding="utf-8") + ".agent/rules/\n", encoding="utf-8"
        )
    dest = _dest_140a(tmp_path, "U")
    outside = tmp_path / "outside_148a"
    outside.mkdir()
    if residue:
        (outside / "extra.txt").write_text("precious\n", encoding="utf-8")
    (outside / "keep.md").write_text("precious too\n", encoding="utf-8")
    _make_link_148a(kind, dest / ".agent" / "rules", outside)
    return motor, dest, outside


@pytest.mark.parametrize("dry_run", [False, True])
def test_148a_h1_prune_through_a_junction_is_refused_at_preflight(
    tmp_path, capsys, dry_run
):
    """H1/H2: a residue the walk reaches THROUGH a junction (``rules/extra.txt`` with
    ``.agent/rules`` -> outside) is a PRUNE entry whose real location is outside the
    destination. The sync stops at PREFLIGHT P4 (rc=1, real or dry-run) with the
    destination and the external directory byte-identical. Before the fix the prune
    deleted ``extra.txt`` outside the destination with rc=0.

    Mutation-to-prove: drop the PRUNE loop from ``_write_target_problems`` AND the
    chain check from ``_prune_selected_residues`` and the external file is gone.
    """
    motor, dest, outside = _linked_rules_148a(tmp_path, "junction", copies=False)
    before_dest, before_out = _tree_140a(dest), _tree_140a(outside)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert _tree_140a(outside) == before_out, out
    assert rc == 1, out
    assert "[PLAN] PRUNE" in out and "rules/extra.txt" in out
    assert "[PREFLIGHT] FAIL P4: .agent/rules es un symlink o junction" in out
    assert "borraria" in out
    assert _tree_140a(dest) == before_dest


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("kind", _LINK_KINDS_148A)
def test_148a_h1_copy_through_a_link_outside_config_context_is_refused_at_preflight(
    tmp_path, capsys, kind, dry_run
):
    """H1/H2: a planned COPY/UPDATE whose ancestor is a symlink or junction stops at
    PREFLIGHT P4 even when the link is NOT under ``config/`` / ``context/`` (the 140a
    preflight only judged those two). Destination and external directory stay
    byte-identical. Before the fix the copy overwrote the external ``keep.md``.

    No residue is left outside (``residue=False``): the prune cannot refuse this on its
    own, so only the copy-side check stands between the sync and the external file.

    Mutation-to-prove: restore the ``config``/``context``-only condition in
    ``_one_target_problems`` and the external file is rewritten (rc=0).
    """
    motor, dest, outside = _linked_rules_148a(
        tmp_path, kind, copies=True, residue=False
    )
    before_dest, before_out = _tree_140a(dest), _tree_140a(outside)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert _tree_140a(outside) == before_out, out
    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P4: .agent/rules es un symlink o junction" in out
    assert _tree_140a(dest) == before_dest


@pytest.mark.parametrize("kind", _LINK_KINDS_148A)
def test_148a_h1_prune_and_copy_refuse_again_at_the_point_of_use(tmp_path, kind):
    """H1, second layer (defence in depth): called WITHOUT the preflight, the prune
    skips a residue reached through a link (nothing deleted, nothing reported removed)
    and the copy raises ``OSError`` before writing through it.

    Mutation-to-prove: take the chain check out of ``_prune_selected_residues`` (or of
    ``_copy_one_file``) and the matching assert goes red (external file deleted /
    rewritten, no ``OSError``).
    """
    motor, dest, outside = _linked_rules_148a(tmp_path, kind, copies=True)
    agent = dest / ".agent"
    before_out = _tree_140a(outside)

    removed = ias._prune_selected_residues(agent, [Path("rules/extra.txt")], False)

    assert removed == []
    assert _tree_140a(outside) == before_out
    with pytest.raises(OSError, match="symlink o junction"):
        ias.copy_tree(motor, agent, allowlist=ias.read_manifest_allowlist(motor.parent))
    assert _tree_140a(outside) == before_out


@pytest.mark.parametrize("kind", _LINK_KINDS_148A)
def test_148a_h1_a_residue_that_is_a_link_is_removed_as_a_link_only(
    tmp_path, capsys, kind
):
    """H1: when the residue IS the link (``.agent/rules`` is not in the motor) the
    prune removes the link itself and never what it points at. Before the fix a
    junction made ``shutil.rmtree`` raise ``OSError`` half-way through the sync.

    Mutation-to-prove: route link residues back to ``shutil.rmtree`` / ``unlink`` and
    the junction case raises; delete the ``is_link_like`` branch and the sync crashes
    or the external directory is touched.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    outside = tmp_path / "outside_148a"
    outside.mkdir()
    (outside / "extra.txt").write_text("precious\n", encoding="utf-8")
    link = dest / ".agent" / "rules"
    _make_link_148a(kind, link, outside)
    before_out = _tree_140a(outside)

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert "[PRUNED] rules" in out
    assert not os.path.lexists(link)
    assert _tree_140a(outside) == before_out
    assert (outside / "extra.txt").read_text(encoding="utf-8") == "precious\n"


@pytest.mark.parametrize("where", ["context", "rules"])
@pytest.mark.parametrize("kind", _LINK_KINDS_148A)
def test_148a_h4_an_internal_link_on_a_write_path_is_refused_by_declared_policy(
    tmp_path, capsys, kind, where
):
    """H4 (declared policy, fail-closed): a symlink/junction whose real path stays
    INSIDE ``.agent/`` itself is refused too, under ``context/`` (a 140a class dir) and
    under any other ``.agent/`` directory. The ``context`` case was ALREADY refused by
    140a (protected class dir): it stays as a regression control and only ``rules``
    proves the 148a policy. There is no exception for internal links on plan writes; auxiliary targets outside ``.agent/`` keep their own boundary
    rule (see the b7 control above).

    Mutation-to-prove: accept a plan-entry link whose ``_escapes_boundary`` is False
    (the target is inside ``.agent/``, so it is not escaping) and the sync no longer
    stops at preflight P4.
    """
    motor, dest, _outside = _linked_rules_148a(tmp_path, "symlink", copies=True)
    real = dest / ".agent" / "real_dir_inside_agent"
    real.mkdir()
    (real / "keep.md").write_text("inside\n", encoding="utf-8")
    link = dest / ".agent" / where
    if ias.is_link_like(link):
        try:
            os.unlink(link)
        except OSError:
            os.rmdir(link)
    elif link.exists():
        shutil.rmtree(link)
    _make_link_148a(kind, link, real)
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 1, out
    assert f"[PREFLIGHT] FAIL P4: .agent/{where} es un symlink o junction" in out
    assert _tree_140a(dest) == before


def test_148a_h1_copy_refuses_before_creating_a_directory_through_a_link(
    tmp_path,
):
    """H1: ``_copy_allowlisted_dir`` creates child DIRECTORIES too. With ``rules`` a
    link and the motor shipping only ``rules/sub/f.md``, the copy must refuse before
    ``mkdir`` creates ``sub`` outside the destination (the empty directory is not a
    file, so it is asserted on its own).

    Mutation-to-prove: take ``_require_no_link_in_chain(dest_root, child_rel)`` out of
    the directory branch of ``_copy_allowlisted_dir`` and ``outside/sub`` appears.
    """
    motor, dest, outside = _linked_rules_148a(
        tmp_path, "symlink", copies=True, residue=False, nested=True
    )
    # `rules/sub` is the first child the walk meets: the file check never gets a turn.
    with pytest.raises(OSError, match="symlink o junction"):
        ias.copy_tree(
            motor, dest / ".agent", allowlist=ias.read_manifest_allowlist(motor.parent)
        )

    assert not (outside / "sub").exists()
    assert not (outside / "sub" / "f.md").exists()


_AUX_CASES_148A = ["microagents", "glossary", "memory", "audits"]


def _aux_case_148a(tmp_path: Path, case: str, kind: str):
    """Motor with the templates the non-plan steps copy + a destination where ONE path
    those steps write is a link. Returns ``(motor, dest, watched)``: ``watched`` is the
    directory that must stay empty (it is the link target, or holds the dangling one).
    """
    motor = _motor_140a(tmp_path)
    templates = motor.parent / "agent_system" / "templates"
    (templates / "microagents").mkdir(parents=True)
    (templates / "glossary.md").write_text("glossary\\n", encoding="utf-8")
    (templates / "microagents" / "m.md").write_text("micro\\n", encoding="utf-8")
    memory = motor / "runtime" / "memory"
    memory.mkdir(parents=True)
    (memory / "memory_rules.md").write_text("rules\\n", encoding="utf-8")
    dest = _dest_140a(tmp_path, "U")
    agent = dest / ".agent"
    watched = tmp_path / "outside_aux_148a"
    watched.mkdir()
    if case == "glossary":
        if not _make_file_link_140a(agent / "glossary.md", watched / "not_there.md"):
            pytest.skip("cannot create a file symlink here")
    elif case == "memory":
        # an INTERNAL link (target inside .agent/): policy B refuses it too
        watched = agent / "real_memory_148a"
        watched.mkdir()
        _make_link_148a(kind, agent / "runtime" / "memory", watched)
    else:
        _make_link_148a(kind, agent / case, watched)
    return motor, dest, watched


@pytest.mark.parametrize("kind", _LINK_KINDS_148A)
@pytest.mark.parametrize("case", _AUX_CASES_148A)
def test_148a_h1_auxiliary_steps_do_not_write_through_a_link(
    tmp_path, capsys, case, kind
):
    """H1 (BA07 F1): the steps outside the plan -- microagents, glossary.md,
    runtime/memory/memory_rules.md and audits/system_health -- are P4 write targets.
    A link on their path stops the sync at preflight (rc=1, destination and watched
    directory byte-identical); before, each wrote through it with rc=0: microagents ->
    ``m.md`` outside, a DANGLING ``glossary.md`` symlink -> ``copy2`` created the file
    it points at, an internal ``runtime/memory`` junction -> ``memory_rules.md`` went
    through it (contradicting H4-B), ``audits`` -> ``system_health`` created outside.

    Mutation-to-prove: take the matching entry out of ``_collect_write_targets`` (or
    restore the ``is_plan``-only link condition for ``memory``) and its case is rc=0.
    """
    if case == "glossary" and kind == "junction":
        pytest.skip("glossary.md is a file: only the symlink variant exists")
    motor, dest, watched = _aux_case_148a(tmp_path, case, kind)
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys)

    assert sorted(p.name for p in watched.iterdir()) == [], out
    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P4" in out
    assert _tree_140a(dest) == before


@pytest.mark.parametrize("kind", _LINK_KINDS_148A)
@pytest.mark.parametrize("case", _AUX_CASES_148A)
def test_148a_h1_auxiliary_steps_refuse_again_at_the_point_of_use(tmp_path, case, kind):
    """H1, second layer for the auxiliary steps: called WITHOUT the preflight, none of
    ``copy_knowledge_docs`` / ``sync_memory_rules`` / ``_ensure_system_health_audits_dir``
    leaves anything in the watched directory (they raise ``OSError``, or -- the
    dangling ``glossary.md`` symlink -- replace the link instead of following it).

    Mutation-to-prove: put ``shutil.copy2`` back in ``copy_knowledge_docs`` or drop the
    ``_require_no_link_in_chain`` call of the matching step and its case fails.
    """
    if case == "glossary" and kind == "junction":
        pytest.skip("glossary.md is a file: only the symlink variant exists")
    motor, dest, watched = _aux_case_148a(tmp_path, case, kind)
    agent = dest / ".agent"
    step = {
        "microagents": lambda: ias.copy_knowledge_docs(motor.parent, agent),
        "glossary": lambda: ias.copy_knowledge_docs(motor.parent, agent),
        "memory": lambda: ias.sync_memory_rules(motor, agent),
        "audits": lambda: ias._ensure_system_health_audits_dir(agent),
    }[case]

    refused: list[OSError] = []
    try:
        step()
    except OSError as exc:
        refused.append(exc)  # refusing is fine; what matters is the watched dir

    assert sorted(p.name for p in watched.iterdir()) == []


@pytest.mark.parametrize(
    "case",
    [
        "destination_context",
        "gitleaks",
        "project",
        "memory_rules",
    ],
)
def test_148a_h1_auxiliary_final_link_is_p4_preflight_before_any_mutation(
    tmp_path, capsys, case
):
    """A dangling final auxiliary target is a P4 write target, not an absence.

    The complete sync must reject the target before it mutates the destination or
    the external sentinel.  This is the mutation control for the second-round P4
    entries: removing the matching ``aux.append`` from ``_collect_write_targets``
    makes the selected case proceed to its point-of-use guard (or write path), so
    the preflight assertion turns red.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    outside = tmp_path / "outside_final_aux_148a"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("untouched\n", encoding="utf-8")

    if case == "destination_context":
        link = dest / ".agent" / "config" / "destination_context.json"
        target = outside / "destination_context.json"
    elif case == "gitleaks":
        template = motor.parent / "agent_system" / "templates"
        template.mkdir(parents=True, exist_ok=True)
        (template / "gitleaks.config.toml").write_text(
            "title = 'seed'\n", encoding="utf-8"
        )
        link = dest / ".gitleaks.toml"
        target = outside / ".gitleaks.toml"
    elif case == "project":
        template = motor.parent / "agent_system" / "templates"
        template.mkdir(parents=True, exist_ok=True)
        (template / "PROJECT_TEMPLATE.md").write_text(
            TEMPLATE_WITH_PREFIX, encoding="utf-8"
        )
        link = dest / "PROJECT.md"
        target = outside / "PROJECT.md"
    else:
        source = motor / "runtime" / "memory"
        source.mkdir(parents=True)
        (source / "memory_rules.md").write_text("rules\n", encoding="utf-8")
        link = dest / ".agent" / "runtime" / "memory" / "memory_rules.md"
        target = outside / "memory_rules.md"

    link.parent.mkdir(parents=True, exist_ok=True)
    if not _make_file_link_140a(link, target):
        pytest.skip("cannot create a file symlink here")

    before_dest = _tree_140a(dest)
    before_outside = _tree_140a(outside)
    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P4" in out
    assert _tree_140a(dest) == before_dest
    assert _tree_140a(outside) == before_outside
    assert sentinel.read_text(encoding="utf-8") == "untouched\n"


# ---------------------------------------------------------------------------
# WOT-2026-126a-1: el --sync sin --prefix no borra el ticket_prefix de un link con BOM,
# ni de ninguno que no pueda leer. Medido en 2026-11-01: link con BOM + prefijo FDL +
# `--sync --dry-run` => `"ticket_prefix": null`. Todo fixture bajo `tmp_path`; los dos
# links reales de la ficha NO se tocan.
# ---------------------------------------------------------------------------

_BOM_126A = b"\xef\xbb\xbf"
_LINK_REL_126A = Path(".agent") / "config" / "motor_destination_link.json"


def _link_126a(dest: Path, raw: bytes) -> Path:
    link = dest / _LINK_REL_126A
    link.parent.mkdir(parents=True, exist_ok=True)
    link.write_bytes(raw)
    return link


def _prefixed_payload_126a() -> bytes:
    return json.dumps(
        {"motor_root": "x", "destination_id": "dest", "ticket_prefix": "FDL"}
    ).encode("utf-8")


def _prefix_on_disk_126a(link: Path) -> object:
    return json.loads(link.read_text(encoding="utf-8"))["ticket_prefix"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_126a1_sync_without_prefix_keeps_the_prefix_of_a_bom_link(
    tmp_path, capsys, dry_run
):
    """DoD (5): the real sync over a link with BOM keeps `FDL`. Before the fix,
    ``json.loads`` rejected the decoded BOM-prefixed text and the sync wrote null
    (dry-run printed the null payload).

    Mutation-to-prove: M1 -- read the link with `utf-8` again inside the helper and
    this goes red at `assert rc == 0` (the BOM link is UNREADABLE, so the sync stops
    at preflight P7 with rc 1).
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    link = _link_126a(dest, _BOM_126A + _prefixed_payload_126a())

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert rc == 0, out
    if dry_run:
        assert '"ticket_prefix": "FDL"' in out
        assert link.read_bytes().startswith(_BOM_126A)
    else:
        assert _prefix_on_disk_126a(link) == "FDL"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("raw", "cause"),
    [
        (b'{"motor_root": "C:\\x", "ticket_prefix": "FDL"}', "json"),
        (b"{ not json", "json"),
        (b'{"ticket_prefix": "\xff\xfe"}', "decode"),
        (b'["ticket_prefix"]', "not-a-dict"),
    ],
)
def test_126a1_sync_without_prefix_fails_on_an_unreadable_link_and_writes_nothing(
    tmp_path, capsys, raw, cause, dry_run
):
    """DoD (3): UNREADABLE (bad escape, bad JSON, bad bytes, not a dict) + no
    `--prefix` => rc 1, the message names the file and the cause, the destination is
    byte-identical (preflight, before any copy) and no `ticket_prefix: null` exists.

    Mutations: M2 -- drop the UNREADABLE branch (treat as "no prefix") and rc is 0 with
    the link rewritten; M5 -- write null on UNREADABLE and the link bytes change.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    link = _link_126a(dest, raw)
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P7" in out
    assert "motor_destination_link.json" in out
    assert cause in out
    assert "--prefix" in out
    assert link.read_bytes() == raw
    assert _tree_140a(dest) == before


@pytest.mark.parametrize("dry_run", [False, True])
def test_152d_sync_non_string_ticket_prefix_reports_p7_and_writes_nothing(
    tmp_path, capsys, dry_run
):
    """Sync reports P7 for a readable link whose prefix has the wrong type."""
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    raw = json.dumps(
        {"motor_root": "x", "destination_id": "dest", "ticket_prefix": 123}
    ).encode("utf-8")
    link = _link_126a(dest, raw)
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P7" in out
    assert "ticket_prefix no es string" in out
    assert link.read_bytes() == raw
    assert _tree_140a(dest) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("closing", [b"", b"]" * 5000])
def test_126a1_sync_fails_cleanly_on_a_deeply_nested_link(
    tmp_path, capsys, closing, dry_run
):
    """Round 2: `json.loads` raises RecursionError (not ValueError) on thousands of
    nested brackets, open or closed. The sync must answer like for any other
    unreadable link -- rc 1, P7 naming `json`, destination byte-identical -- not die
    with a traceback.

    Mutation-to-prove: drop RecursionError from the helper's except and the sync
    raises instead of returning 1.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    raw = b"[" * 5000 + closing
    link = _link_126a(dest, raw)
    before = _tree_140a(dest)

    rc, out = _sync_140a(motor, dest, capsys, dry_run=dry_run)

    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P7" in out
    assert "json" in out
    assert link.read_bytes() == raw
    assert _tree_140a(dest) == before


def test_126a1_explicit_prefix_repairs_an_unreadable_link(tmp_path, capsys):
    """With an explicit `--prefix` the unreadable link is REPAIRED, not refused: the
    caller states the one field that cannot be recovered, nothing readable is lost
    (every other field is regenerated from the motor on each sync anyway), and the
    alternative -- refusing -- would leave no way to fix a broken link from the CLI.

    Mutation-to-prove: make P7 ignore `ticket_prefix` and this is rc 1.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    link = _link_126a(dest, b"{ not json")

    rc, out = _sync_140a(motor, dest, capsys, ticket_prefix="XXX")

    assert rc == 0, out
    assert _prefix_on_disk_126a(link) == "XXX"


def test_126a1_sync_explicit_prefix_non_string_workspace_raises_after_copy(
    tmp_path, capsys
):
    """I5c: --sync lanza tras copy_tree, dejando ficheros ya copiados."""
    motor_agent = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    motor_root = motor_agent.parent
    write_motor_destination_link(
        project_agent=dest / ".agent",
        motor_root=motor_root,
        destination_root=dest,
        motor_version="9.9",
        ticket_prefix="XXX",
    )
    link = dest / _LINK_REL_126A
    payload = json.loads(link.read_text(encoding="utf-8"))
    payload["motor_workspace_root"] = 123
    link.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ias.MotorLinkUnreadableError, match="no es string"):
        _sync_140a(motor_agent, dest, capsys, ticket_prefix="XXX")

    assert (dest / ".agent" / "context" / "destination_map.md").is_file()


def test_126a1_missing_link_in_a_new_destination_is_still_created(tmp_path, capsys):
    """Control (M4): MISSING is not UNREADABLE. A destination with no link yet gets one
    from a sync without `--prefix`, with a null prefix.

    Mutation-to-prove: M4 -- treat MISSING as UNREADABLE and rc becomes 1.
    """
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    assert not (dest / _LINK_REL_126A).exists()

    rc, out = _sync_140a(motor, dest, capsys)

    assert rc == 0, out
    assert _prefix_on_disk_126a(dest / _LINK_REL_126A) is None


def test_126a1_writer_refuses_null_on_unreadable_but_honours_clear(tmp_path):
    """The writer itself (the layer under both entry points): UNREADABLE + no prefix
    raises; `clear_ticket_prefix=True` is the explicit way to null and still works.

    Mutation-to-prove: M3 -- let a non-dict count as OK (data={}) and the first raise
    disappears.
    """
    link = _write_link(tmp_path, prefix="WOT")
    link.write_bytes(b'["not", "a", "dict"]')
    with pytest.raises(ias.MotorLinkUnreadableError, match="not-a-dict"):
        _write_link(tmp_path, prefix=None)
    assert link.read_bytes() == b'["not", "a", "dict"]'

    link.unlink()
    link = _write_link(tmp_path, prefix="WOT")
    link = _write_link(tmp_path, prefix=None, clear_ticket_prefix=True)
    assert _prefix_on_disk_126a(link) is None


# ---------------------------------------------------------------------------
# WOT-2026-148b: auxiliary writers reject a final internal link before mutation.
# ---------------------------------------------------------------------------


def _internal_aux_case_148b(tmp_path: Path, case: str) -> tuple[Path, Path, Path, Path]:
    """Create one auxiliary final-link fixture pointing at destination agents.json."""
    motor = _motor_140a(tmp_path)
    dest = _dest_140a(tmp_path, "U")
    agent = dest / ".agent"
    agents = agent / "config" / "agents.json"
    templates = motor.parent / "agent_system" / "templates"

    if case == "memory":
        source = motor / "runtime" / "memory"
        source.mkdir(parents=True)
        (source / "memory_rules.md").write_text("rules\n", encoding="utf-8")
        link = agent / "runtime" / "memory" / "memory_rules.md"
    elif case == "project":
        templates.mkdir(parents=True, exist_ok=True)
        (templates / "PROJECT_TEMPLATE.md").write_text(
            TEMPLATE_WITH_PREFIX, encoding="utf-8"
        )
        link = dest / "PROJECT.md"
    elif case == "repomix":
        templates.mkdir(parents=True, exist_ok=True)
        (templates / "repomix.config.json").write_text(
            '{"repomix": true}\n', encoding="utf-8"
        )
        link = dest / "repomix.config.json"
    elif case == "gitignore":
        link = dest / ".gitignore"
        link.unlink()
    elif case == "motor_link":
        link = agent / "config" / "motor_destination_link.json"
    else:
        raise AssertionError(f"unknown auxiliary case: {case}")

    link.parent.mkdir(parents=True, exist_ok=True)
    if not _make_file_link_140a(link, agents):
        pytest.skip("cannot create a file symlink here")
    return motor, dest, link, agents


def _assert_internal_aux_sync_refused_148b(
    tmp_path: Path, capsys, case: str, *, dry_run: bool = False
) -> None:
    """Assert P4 rejects an internal final auxiliary link without changing the tree."""
    motor, dest, link, agents = _internal_aux_case_148b(tmp_path, case)
    before_dest = _tree_140a(dest)
    before_agents = agents.read_bytes()
    kwargs: dict[str, object] = {"dry_run": dry_run}
    if case == "project":
        kwargs["ticket_prefix"] = "XXX"

    rc, out = _sync_140a(motor, dest, capsys, **kwargs)

    assert rc == 1, out
    assert "[PREFLIGHT] FAIL P4" in out
    assert str(link.relative_to(dest)).replace("\\", "/") in out
    assert _tree_140a(dest) == before_dest
    assert agents.read_bytes() == before_agents
    json.loads(agents.read_text(encoding="utf-8"))


@pytest.mark.parametrize("dry_run", [False, True])
def test_148b_d01_memory_rules_internal_link_fails_before_mutation(
    tmp_path, capsys, dry_run
):
    """F1: memory_rules.md as an internal link is rejected in real and dry sync."""
    _assert_internal_aux_sync_refused_148b(tmp_path, capsys, "memory", dry_run=dry_run)


def test_148b_d02_project_prefix_internal_link_fails_before_mutation(tmp_path, capsys):
    """F2: --prefix cannot update PROJECT.md through an internal link."""
    _assert_internal_aux_sync_refused_148b(tmp_path, capsys, "project")


def test_148b_d03_repomix_internal_link_fails_before_mutation(tmp_path, capsys):
    """F2b: repomix.config.json cannot be copied through an internal link."""
    _assert_internal_aux_sync_refused_148b(tmp_path, capsys, "repomix")


def test_148b_d04_gitignore_internal_link_fails_before_mutation(tmp_path, capsys):
    """F2c: projection ignores cannot be appended through an internal link."""
    _assert_internal_aux_sync_refused_148b(tmp_path, capsys, "gitignore")


def test_148b_d05_motor_link_internal_link_fails_before_mutation(tmp_path, capsys):
    """F2d: the motor link cannot be written through an internal link."""
    _assert_internal_aux_sync_refused_148b(tmp_path, capsys, "motor_link")


def test_148b_d06_direct_auxiliary_writers_do_not_follow_internal_links(tmp_path):
    """All five auxiliary writers refuse the same internal final-link hazard directly."""
    for case in ("memory", "project", "repomix", "gitignore", "motor_link"):
        case_root = tmp_path / case
        motor, dest, _link, agents = _internal_aux_case_148b(case_root, case)
        before = agents.read_bytes()

        with pytest.raises(OSError, match="symlink o junction"):
            if case == "memory":
                sync_memory_rules(motor, dest / ".agent")
            elif case == "project":
                ias._write_prefix_to_project_md(dest, "XXX", False)
            elif case == "repomix":
                ias.copy_repomix_config(motor.parent, dest)
            elif case == "gitignore":
                ensure_destination_projections_ignored(dest)
            else:
                write_motor_destination_link(
                    project_agent=dest / ".agent",
                    motor_root=motor.parent,
                    destination_root=dest,
                    motor_version="9.9",
                )
        assert agents.read_bytes() == before


def test_148b_d08_require_no_link_at_has_no_implicit_call_contract(tmp_path):
    """Every call supplies an explicit relative path and the helper has no dead branch."""
    source = Path(ias.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_require_no_link_at"
    ]
    assert calls
    assert all(any(keyword.arg == "rel" for keyword in call.keywords) for call in calls)
    assert all(
        not (
            len(call.args) > 1
            and isinstance(call.args[1], ast.Constant)
            and isinstance(call.args[1].value, str)
            and not Path(call.args[1].value).is_absolute()
        )
        for call in calls
    )
    helper = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_require_no_link_at"
    )
    assert helper.args.defaults == []
    body_lines = source.splitlines()[helper.lineno - 1 : helper.end_lineno]
    assert "rel is None" not in "\n".join(body_lines)


def test_148b_d09_tree_includes_dangling_links(tmp_path):
    """The tree snapshot records both a real file and a dangling file symlink."""
    (tmp_path / "real.txt").write_text("real\n", encoding="utf-8")
    dangling = tmp_path / "dangle.txt"
    if not _make_file_link_140a(dangling, tmp_path / "missing.txt"):
        pytest.skip("cannot create a file symlink here")

    snapshot = _tree_140a(tmp_path)

    assert set(snapshot) == {"real.txt", "dangle.txt"}


def test_148b_d10_collect_write_targets_has_one_project_entry(tmp_path):
    """PROJECT.md is listed once when the template and ticket prefix both apply."""
    motor = _motor_140a(tmp_path)
    templates = motor.parent / "agent_system" / "templates"
    templates.mkdir(parents=True, exist_ok=True)
    (templates / "PROJECT_TEMPLATE.md").write_text(
        TEMPLATE_WITH_PREFIX, encoding="utf-8"
    )
    project_agent = tmp_path / "dest" / ".agent"
    project_agent.mkdir(parents=True)

    targets = ias._collect_write_targets(motor, project_agent, ias.SyncPlan(), "XXX")

    assert sum(rel == Path("PROJECT.md") for rel, _is_plan in targets) == 1


def test_622a_a02_destination_papers_stay_untouched(tmp_path: Path) -> None:
    """a-02 preserves every destination paper.

    Before: destination papers exist.
    During: sync quietly.
    After: a-02 keeps their bytes and names.
    """
    source, destination, allowlist = _papers_622a(tmp_path)
    planning = destination / "planning"
    planning.mkdir()
    (planning / "PAPEL.md").write_bytes(b"destino\n")
    (planning / "MIO.md").write_bytes(b"mio\n")

    copy_tree(source, destination, allowlist=allowlist, quiet=True)
    contents = [
        (planning / "PAPEL.md").read_bytes(),
        (planning / "MIO.md").read_bytes(),
    ]
    files = _files_622a(destination)

    assert contents == [b"destino\n", b"mio\n"], f"a-02 pisa: {contents}"
    assert files == ["config/agents.json", "planning/MIO.md", "planning/PAPEL.md"], (
        f"a-02 llega: {files}"
    )


def test_622a_a03_dry_run_plans_papers_as_protect(tmp_path: Path) -> None:
    """a-03 plans protection without writing.

    Before: destination is empty.
    During: dry-run the copy.
    After: a-03 records protection and writes nothing.
    """
    source, destination, allowlist = _papers_622a(tmp_path)
    plan: list[tuple[str, str, str]] = []

    copy_tree(
        source, destination, allowlist=allowlist, dry_run=True, plan=plan, quiet=True
    )
    expected = [
        ("COPY", "config/agents.json", "el destino no lo tiene"),
        (
            "PROTECT",
            "planning/PAPEL.md",
            "destination-owned: el motor no deposita nada aqui",
        ),
        (
            "PROTECT",
            "planning/sub/OTRO.md",
            "destination-owned: el motor no deposita nada aqui",
        ),
    ]

    assert sorted(plan) == expected, f"a-03 plan: {plan}"
    assert list(destination.iterdir()) == [], (
        f"a-03 escribe: {list(destination.iterdir())}"
    )


def test_622a_a04_destination_papers_are_not_residues(tmp_path: Path) -> None:
    """a-04 reports only the foreign file.

    Before: destination-owned and foreign files exist.
    During: detect residues.
    After: a-04 excludes destination-owned planning files.
    """
    source, destination, _allowlist = _papers_622a(tmp_path)
    planning = destination / "planning"
    (planning / "sub").mkdir(parents=True)
    (planning / "MIO.md").write_bytes(b"mio\n")
    (planning / "sub" / "MIO2.md").write_bytes(b"mio2\n")
    (destination / "viejo.txt").write_bytes(b"viejo\n")

    residues = detect_destination_residues(source, destination)

    assert sorted(path.as_posix() for path in residues) == ["viejo.txt"], (
        f"a-04 residuo: {residues}"
    )


def test_622a_a07_file_named_planning_survives_sync(tmp_path: Path) -> None:
    """a-07 keeps a destination file named planning.

    Before: planning is a destination file.
    During: sync the motor.
    After: a-07 keeps the file and succeeds.
    """
    motor = _motor_140a(tmp_path)
    (motor / "planning").mkdir()
    (motor / "planning" / "PAPEL.md").write_bytes(b"motor\n")
    destination = tmp_path / "dest" / ".agent"
    (destination / "config").mkdir(parents=True)
    (destination / "config" / "hooks_config.json").write_text(
        _jdump(_MOTOR_HOOKS_140A), encoding="utf-8"
    )
    (destination / "planning").write_bytes(b"mio\n")
    before = (destination / "planning").read_bytes()

    rc = sync_agent_system(motor, destination)
    papers = [
        path.read_bytes() for path in destination.glob("planning") if path.is_file()
    ]

    assert papers == [before], f"a-07 borra: {papers}"
    assert rc == 0, f"a-07 rc: {rc}"
