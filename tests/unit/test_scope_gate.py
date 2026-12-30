"""Tests for scope gate functionality in agent_controller.py."""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# Add the agent directory to path for imports
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
_AGENT_DIR = _PROJECT_ROOT / ".agent"
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))

import scope_gate  # noqa: E402
from agent_controller import (  # noqa: E402
    PROJECT_ROOT,
    _exclude_files,
    _handle_mark_ready,
    _scope_gate_allows_close,
    check_scope_gate,
    get_changed_files,
    parse_files_likely_touched,
)
from scope_gate import record_scope_override  # noqa: E402


# Use the same PROJECT_ROOT as the implementation resolves at runtime
_MOTOR_ROOT = PROJECT_ROOT.resolve()


class TestParseFilesLikelyTouched:
    """Test parsing of Files Likely Touched section."""

    def test_parse_simple_files(self):
        """Test parsing simple file list."""
        content = """
## Files Likely Touched

- file1.py
- file2.md
- `file3.txt`
- "file4.json"

## Next Section
        """
        files = parse_files_likely_touched(content)
        expected = {
            str((_MOTOR_ROOT / "file1.py").resolve()),
            str((_MOTOR_ROOT / "file2.md").resolve()),
            str((_MOTOR_ROOT / "file3.txt").resolve()),
            str((_MOTOR_ROOT / "file4.json").resolve()),
        }
        assert files == expected

    def test_parse_no_section(self):
        """Test parsing when no section exists."""
        content = "Some other content"
        files = parse_files_likely_touched(content)
        assert files == set()

    def test_parse_empty_section(self):
        """Test parsing empty section."""
        content = """
## Files Likely Touched

## Next Section
"""
        files = parse_files_likely_touched(content)
        assert files == set()

    def test_parse_with_bullets_and_quotes(self):
        """Test parsing with various formats."""
        content = """
## Files Likely Touched

* file1.py
- file2.md
`file3.txt`
"file4.json"
file5.py

## Next
        """
        files = parse_files_likely_touched(content)
        expected = {
            str((_MOTOR_ROOT / f"file{i}.{ext}").resolve())
            for i, ext in [(1, "py"), (2, "md"), (3, "txt"), (4, "json"), (5, "py")]
        }
        assert files == expected

    def test_parse_flt_with_trailing_annotation_after_path(self):
        """WOT-2026-016s: a bullet with a descriptive annotation after the
        path (e.g. "`scripts/foo.py` (nuevo, el gate)") must still resolve to
        the path, not be discarded because the annotation contains a space."""
        content = """
## Files Likely Touched

- `scripts/foo.py` (nuevo, el gate)

## Next Section
        """
        files = parse_files_likely_touched(content)
        expected = {str((_MOTOR_ROOT / "scripts/foo.py").resolve())}
        assert files == expected

    def test_parse_flt_path_with_literal_space_is_inert_not_dangerous(self):
        """WOT-2026-016s (Rev2 nit): a bullet whose path itself contains a
        literal space (`scripts/foo bar.py`) is truncated to the first token
        (`scripts/foo`) instead of being dropped. This documents that the
        truncation is INERT, not dangerous: the scope gate only subtracts the
        whitelist from changed files by exact resolved-path equality, so a
        partial token that matches no real file never removes anything
        (fail-safe) and can never produce a false ALLOW. Paths with literal
        spaces do not exist in this repo, so this is a benign edge case."""
        content = """
## Files Likely Touched

- `scripts/foo bar.py`

## Next Section
        """
        files = parse_files_likely_touched(content)
        # Truncated to the partial token, which resolves to a path matching no
        # real file -> inert in the gate (subtraction is by exact equality).
        assert files == {str((_MOTOR_ROOT / "scripts/foo").resolve())}


class TestGetChangedFiles:
    """Test getting changed files from git."""

    @patch("subprocess.run")
    @patch("agent_controller.PROJECT_ROOT", Path("/fake/root"))
    def test_get_changed_files_no_git(self, mock_run):
        """Test when no .git directory."""
        with patch("pathlib.Path.exists", return_value=False):
            result = get_changed_files()
            assert result is None

    @patch("subprocess.run")
    @patch("agent_controller.PROJECT_ROOT", Path("/fake/root"))
    def test_get_changed_files_git_status(self, mock_run):
        """Test parsing git status output with null-byte separator."""
        # Format: "XY path\0" for each entry, renames have two entries "R old\0new\0"
        mock_run.return_value.stdout = (
            "M file1.py\0A file2.md\0D file3.txt\0R old.py\0new.py\0?? untracked.json\0"
        )
        mock_run.return_value.returncode = 0
        with patch("pathlib.Path.exists", return_value=True):
            result = get_changed_files()
            expected = {
                str((Path("/fake/root") / "file1.py").resolve()),
                str((Path("/fake/root") / "file2.md").resolve()),
                str((Path("/fake/root") / "file3.txt").resolve()),
                str((Path("/fake/root") / "new.py").resolve()),
                str((Path("/fake/root") / "untracked.json").resolve()),
            }
            assert result == expected

    @patch("subprocess.run")
    @patch("agent_controller.PROJECT_ROOT", Path("/fake/root"))
    def test_get_changed_files_rename_format(self, mock_run):
        """Test parsing rename with proper porcelain -z format."""
        # Rename: R old.py\0new.py\0
        mock_run.return_value.stdout = "R old.py\0new.py\0"
        mock_run.return_value.returncode = 0
        with patch("pathlib.Path.exists", return_value=True):
            result = get_changed_files()
            # Should only add the new path, not the old one
            expected = {str((Path("/fake/root") / "new.py").resolve())}
            assert result == expected
            assert str((Path("/fake/root") / "old.py").resolve()) not in result

    @patch("subprocess.run")
    @patch("agent_controller.PROJECT_ROOT", Path("/fake/root"))
    def test_get_changed_files_path_with_spaces(self, mock_run):
        """Test parsing paths with spaces using null-byte separator."""
        # Path with spaces: "M file with spaces.py\0"
        mock_run.return_value.stdout = "M file with spaces.py\0?? another file.md\0"
        mock_run.return_value.returncode = 0
        with patch("pathlib.Path.exists", return_value=True):
            result = get_changed_files()
            expected = {
                str((Path("/fake/root") / "file with spaces.py").resolve()),
                str((Path("/fake/root") / "another file.md").resolve()),
            }
            assert result == expected


class TestCheckScopeGate:
    """Test scope gate checking."""

    def test_check_scope_gate_no_whitelist(self):
        """Test when no whitelist section."""
        content = "No section"
        changed = {"/path/file.py"}
        result = check_scope_gate(content, changed, set())
        assert result["valid"] is True
        assert result["out_of_scope"] == set()
        assert "No Files Likely Touched" in str(result["warnings"])

    def test_check_scope_gate_no_git(self):
        """Test when not git repo."""
        content = "## Files Likely Touched\n- file.py"
        result = check_scope_gate(content, None, set())
        # Ensure standard exclusions are present
        exclude_files = _exclude_files()
        assert any("events.jsonl" in path for path in exclude_files)
        assert "not git-managed" in str(result["warnings"])

    def test_check_scope_gate_in_scope(self):
        """Test files within scope."""
        content = "## Files Likely Touched\n- file.py"
        changed = {str((_MOTOR_ROOT / "file.py").resolve())}
        result = check_scope_gate(content, changed, set())
        assert result["valid"] is True
        assert result["out_of_scope"] == set()

    def test_check_scope_gate_zero_overlap_blocks(self):
        """Test zero overlap blocks closeout."""
        content = "## Files Likely Touched\n- file.py"
        result = check_scope_gate(content, set(), set())
        assert result["valid"] is False
        assert str((_MOTOR_ROOT / "file.py").resolve()) in result["missing_from_diff"]
        assert "None of the declared Files Likely Touched entries" in str(
            result["blocked_reason"]
        )

    def test_check_scope_gate_partial_overlap_warns(self):
        """Test partial overlap warns but does not block."""
        content = """
## Files Likely Touched
- file.py
- other.py
"""
        changed = {str((_MOTOR_ROOT / "file.py").resolve())}
        result = check_scope_gate(content, changed, set())
        assert result["valid"] is True
        assert str((_MOTOR_ROOT / "other.py").resolve()) in result["missing_from_diff"]
        assert any(
            "Partial scope coverage" in warning for warning in result["warnings"]
        )

    def test_check_scope_gate_out_of_scope(self):
        """Test files out of scope."""
        content = "## Files Likely Touched\n- allowed.py"
        changed = {
            str((_MOTOR_ROOT / "allowed.py").resolve()),
            str((_MOTOR_ROOT / "forbidden.py").resolve()),
        }
        result = check_scope_gate(content, changed, set())
        assert result["valid"] is False
        assert str((_MOTOR_ROOT / "forbidden.py").resolve()) in result["out_of_scope"]

    def test_check_scope_gate_exclude_files(self):
        """Test excluded files are ignored."""
        content = "## Files Likely Touched\n- allowed.py"
        changed = {
            str((_MOTOR_ROOT / "allowed.py").resolve()),
            str((_MOTOR_ROOT / "excluded.py").resolve()),
        }
        exclude = {str((_MOTOR_ROOT / "excluded.py").resolve())}
        result = check_scope_gate(content, changed, exclude)
        assert result["valid"] is True
        assert result["out_of_scope"] == set()


class TestHandleMarkReadyScopeGate:
    """Test that --mark-ready stops on guard failures before any closeout."""

    @patch("agent_controller.BUS_AVAILABLE", True)
    @patch("agent_controller._emit_builder_exit")
    @patch("agent_controller._auto_archive_closed_artifacts")
    @patch("agent_controller._sync_mark_ready_targets")
    @patch("agent_controller._reset_circuit_breaker")
    @patch("agent_controller._release_builder_lock")
    @patch("agent_controller._check_circuit_breaker")
    @patch("agent_controller.get_changed_files", return_value=set())
    @patch("agent_controller.read_file")
    def test_mark_ready_blocks_before_closeout(
        self,
        mock_read_file,
        mock_get_changed_files,
        mock_check_breaker,
        mock_release_lock,
        mock_reset_breaker,
        mock_sync_targets,
        mock_archive,
        mock_emit_exit,
    ):
        """--mark-ready blocks before any closeout side effect.

        With no productive diff and a boilerplate execution_log, the
        unconditional implementation-evidence gate (WP-2026-188 Phase 4) blocks
        the handoff. The contract being protected is that a blocked mark-ready:
          - returns 1,
          - performs NO ticket closeout (archive / sync targets / reset breaker),
          - releases the Builder lock so the supervisor can recover, and
          - records exactly one BUILDER_EXIT for the blocked round.

        ``agent_controller.event_bus`` is a lazily-initialized module singleton
        that leaks across tests (it is never reset). We patch it explicitly to a
        stub so the bus-available path is exercised deterministically regardless
        of suite ordering, instead of depending on whether a prior test happened
        to initialize the global.
        """
        plan_content = """# Work Plan

**ID:** WP-2026-142
**Estado:** APPROVED

## Files Likely Touched
- file.py
"""
        log_content = "# Execution Log\n\n**Estado:** IN_PROGRESS"

        def _read_side_effect(path):
            path_str = str(path)
            if "work_plan.md" in path_str:
                return plan_content
            if "execution_log.md" in path_str:
                return log_content
            if "STATE.md" in path_str:
                return "# State\n\n- **Estado actual:** IN_PROGRESS"
            return ""

        mock_read_file.side_effect = _read_side_effect
        mock_check_breaker.return_value = {"open": False, "reason": None}

        # Deterministic bus-available stub: read_events returns [] so no prior
        # bus state is derived, while emit()/_emit_builder_exit fire on block.
        stub_bus = MagicMock()
        stub_bus.read_events.return_value = []

        with patch("agent_controller.event_bus", stub_bus):
            result = _handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )

        assert result == 1
        # No closeout: the ticket must NOT be closed when a guard blocks.
        mock_archive.assert_not_called()
        mock_sync_targets.assert_not_called()
        mock_reset_breaker.assert_not_called()
        # A blocked round is recorded as a single BUILDER_EXIT so the supervisor
        # can recover; this is the failure-recording path, not a success close.
        mock_emit_exit.assert_called_once()
        assert "blocked" in mock_emit_exit.call_args.kwargs["exit_reason"]
        # mark-ready failure is terminal for this Builder round, so the
        # controller must release the lock to allow supervisor recovery.
        mock_release_lock.assert_called_once_with("WP-2026-142", expected_round=None)


class TestScopeGateHints:
    """Test actionable CL-08 hints for workspace memory files."""

    def test_scope_gate_prints_workspace_memory_hint(self, capsys):
        gate_result = {
            "valid": False,
            "out_of_scope": set(),
            "missing_from_diff": {
                str(
                    (
                        Path.cwd()
                        / ".agent"
                        / "runtime"
                        / "memory"
                        / "observations.jsonl"
                    ).resolve()
                )
            },
            "covered_files": set(),
            "warnings": [],
            "blocked_reason": (
                "None of the declared Files Likely Touched entries appeared in the diff"
            ),
        }

        allowed = _scope_gate_allows_close(gate_result, scope_override=None)

        assert allowed is False
        output = capsys.readouterr().out
        assert "This is expected (CL-08)" in output
        assert "--scope-override" in output
        assert ".agent/runtime/memory/" in output


class TestRecordScopeOverrideNoAbsolutePaths:
    """WOT-2026-016e: the scope override note must never persist absolute local
    paths (which embed the local username) to execution_log.md / git history."""

    def test_paths_inside_repo_are_relativized(self):
        """Absolute paths under repo_root -> <REPO_ROOT>/rel/path, no absolute leak."""
        repo_root = _MOTOR_ROOT
        problem_files = {
            str((repo_root / "scripts" / "foo.py").resolve()),
            str((repo_root / "tests" / "bar.py").resolve()),
        }
        captured = {}

        def _capture(status, note):
            captured["status"] = status
            captured["note"] = note
            return True

        record_scope_override(
            "reason",
            problem_files,
            update_log_status_fn=_capture,
            repo_root=repo_root,
        )

        note = captured["note"]
        # The absolute repo root (which contains the username on this machine)
        # must NOT appear in the persisted note.
        assert str(repo_root) not in note
        assert "<REPO_ROOT>/scripts/foo.py" in note
        assert "<REPO_ROOT>/tests/bar.py" in note
        # Forward slashes only; no backslash-style absolute Windows path.
        assert "\\" not in note

    def test_username_prefix_never_leaks(self):
        """Regression: a Windows-style absolute path with a username must not
        survive into the note verbatim (this is the exact bug of 016e)."""
        repo_root = _MOTOR_ROOT
        inside = str((repo_root / "a" / "b.py").resolve())
        problem_files = {inside}
        captured = {}

        record_scope_override(
            "r",
            problem_files,
            update_log_status_fn=lambda s, n: captured.setdefault("note", n),
            repo_root=repo_root,
        )
        note = captured["note"]
        assert "<REPO_ROOT>/a/b.py" in note
        assert str(repo_root) not in note

    def test_path_outside_repo_falls_back_to_basename(self):
        """A path outside repo_root is rendered as basename only, never absolute."""
        repo_root = _MOTOR_ROOT
        # A path guaranteed to be outside the repo root.
        outside = str((repo_root.parent / "some_other_repo" / "secret_dir").resolve())
        outside_file = str(Path(outside) / "leaky.py")
        captured = {}

        record_scope_override(
            "reason",
            {outside_file},
            update_log_status_fn=lambda s, n: captured.setdefault("note", n),
            repo_root=repo_root,
        )
        note = captured["note"]
        assert "leaky.py" in note
        # Neither the absolute path nor its parent directory chain leaks.
        assert outside not in note
        assert str(repo_root.parent) not in note

    def test_no_repo_root_falls_back_to_basename(self):
        """Without repo_root, paths degrade to basename (never absolute)."""
        captured = {}
        abs_path = str((_MOTOR_ROOT / "x" / "y.py").resolve())

        record_scope_override(
            "reason",
            {abs_path},
            update_log_status_fn=lambda s, n: captured.setdefault("note", n),
        )
        note = captured["note"]
        assert "y.py" in note
        assert str(_MOTOR_ROOT) not in note


class TestScopeGateHeadingExactMatch:
    """WOT-2026-019l: heading detection must be exact line match, not substring.

    A prose mention of ``## Files Likely Touched`` (or ``## Builder``) BEFORE
    the real section must NOT open the section and read garbage tokens.
    """

    def test_flt_prose_mention_before_real_section(self):
        """Prose mention of '## Files Likely Touched' before real section
        must resolve the REAL section, not the prose.

        The prose line contains a path-like token (research.) that the
        substring parser would incorrectly capture as a FLT entry.
        """
        content = """# Work Plan

El scope gate lee la seccion `## Files Likely Touched` del work_plan.
research. Esto es prosa, no la seccion real.

## Files Likely Touched
- src/real_file.py

## Next Section
"""
        files = parse_files_likely_touched(content)
        expected = {str((_MOTOR_ROOT / "src/real_file.py").resolve())}
        assert files == expected, f"Expected real FLT file, got: {files}"

    def test_flt_prose_mention_does_not_open_section(self):
        """Prose mention alone (no real section) must NOT open a section.

        The prose line contains a path-like token (research.) that the
        substring parser would incorrectly capture.
        """
        content = """# Work Plan

El parser busca `## Files Likely Touched` en el work_plan.
research. No hay seccion real aqui.
"""
        files = parse_files_likely_touched(content)
        assert files == set(), f"Expected empty set (no real section), got: {files}"

    def test_builder_prose_mention_before_real_section(self):
        """Prose mention of '## Builder' before real section must resolve
        the REAL section for doc-type tickets.

        The prose line contains a path-like token (research.) that the
        substring parser would incorrectly capture.
        """
        content = """# Work Plan

**deliverable_type:** documentation

El fallback lee `## Builder` cuando no hay FLT.
research. Esto es prosa, no la seccion real.

## Builder
- docs/guide.md

## Next Section
"""
        files = parse_files_likely_touched(content, deliverable_type="documentation")
        expected = {str((_MOTOR_ROOT / "docs/guide.md").resolve())}
        assert files == expected, f"Expected real Builder file, got: {files}"

    def test_flt_section_tokens_prose_mention(self):
        """files_likely_touched_tokens must also reject prose mentions.

        The prose line contains a path-like token (research.) that the
        substring parser would incorrectly capture.
        """
        from scope_gate import files_likely_touched_tokens

        content = """# Work Plan

Mencion de `## Files Likely Touched` en prosa.
research. Esto no es la seccion real.

## Files Likely Touched
- src/real.py
"""
        tokens = files_likely_touched_tokens(content)
        assert tokens == ["src/real.py"], f"Expected ['src/real.py'], got: {tokens}"


class TestScopeGateHeadingEdgeCases:
    """WOT-2026-020c: heading exact match edge cases (trailing content, double-space).

    The exact match ``stripped == "## {heading}"`` (WOT-2026-019l) does NOT
    detect headings with trailing content or double-space. This is intentional
    (fail-closed): the exact match prevents prose mentions from opening
    sections. These tests verify that the edge cases are correctly NOT detected.

    Decision: maintain exact match (fail-closed). If the work_plan format
    evolves to use trailing content or double-space, the section will not be
    detected (visible failure) rather than silently matching wrong content.
    """

    def test_flt_trailing_content_does_not_open_section(self):
        """Heading with trailing content must NOT open the FLT section.

        ``## Files Likely Touched (motor)`` is NOT ``## Files Likely Touched``
        so the section is not opened and no tokens are captured.
        """
        content = """# Work Plan

## Files Likely Touched (motor)
- src/real_file.py

## Next Section
"""
        files = parse_files_likely_touched(content)
        assert files == set(), (
            f"Expected empty set (trailing content must not open section), got: {files}"
        )

    def test_flt_double_space_does_not_open_section(self):
        """Heading with double-space after ## must NOT open the FLT section.

        ``##  Files Likely Touched`` (two spaces) is NOT ``## Files Likely
        Touched`` (one space) so the section is not opened.
        """
        content = "# Work Plan\n\n##  Files Likely Touched\n- src/real_file.py\n"
        files = parse_files_likely_touched(content)
        assert files == set(), (
            f"Expected empty set (double-space must not open section), got: {files}"
        )

    def test_flt_trailing_content_with_real_section_uses_real(self):
        """Trailing-content heading + real heading -> real heading is used.

        If both a trailing-content heading and a real heading exist, the
        parser must resolve the REAL section, not the trailing-content one.
        """
        content = """# Work Plan

## Files Likely Touched (motor)
- src/should_not_capture.py

## Files Likely Touched
- src/real_file.py

## Next Section
"""
        files = parse_files_likely_touched(content)
        expected = {str((_MOTOR_ROOT / "src/real_file.py").resolve())}
        assert files == expected, (
            f"Expected real FLT file (not trailing-content), got: {files}"
        )

    def test_flt_tokens_trailing_content_does_not_open_section(self):
        """files_likely_touched_tokens must also reject trailing-content headings."""
        from scope_gate import files_likely_touched_tokens

        content = """# Work Plan

## Files Likely Touched (motor)
- src/real.py
"""
        tokens = files_likely_touched_tokens(content)
        assert tokens == [], (
            f"Expected [] (trailing content must not open section), got: {tokens}"
        )

    def test_builder_trailing_content_does_not_open_section(self):
        """Heading with trailing content must NOT open the Builder section."""
        content = """# Work Plan

**deliverable_type:** documentation

## Builder (motor)
- docs/guide.md

## Next Section
"""
        files = parse_files_likely_touched(content, deliverable_type="documentation")
        assert files == set(), (
            f"Expected empty set (Builder trailing content must not open), got: {files}"
        )


class TestFltScopeCovers068t:
    """WOT-2026-068t: la forma legitima DIRECTORIO de un bullet FLT cubre los
    ficheros bajo el sin forzar --scope-override en cada cierre.

    Decision del trade-off (documentada en el cierre de la ficha): honrar lo
    declarado -- un bullet con '/' final es un directorio cuyo prefijo cubre
    su contenido; sin slash final el comportamiento es el de siempre (match
    exacto); nada se ensancha mas alla de la declaracion (un hermano
    'reports_extra/' NO casa con 'reports/').
    """

    def test_directorio_declarado_cubre_su_contenido(self) -> None:
        assert scope_gate.flt_scope_covers(
            "orchestrator_pipeline/reports/x.md",
            {"orchestrator_pipeline/reports/"},
        )
        assert scope_gate.flt_scope_covers("reports/a.md", {"reports/"})

    def test_match_exacto_sigue_funcionando(self) -> None:
        assert scope_gate.flt_scope_covers(
            "scripts/check_publication_gate.py",
            {"scripts/check_publication_gate.py"},
        )

    def test_hermano_del_directorio_no_casa(self) -> None:
        assert not scope_gate.flt_scope_covers(
            "orchestrator_pipeline/reports_extra/x.md",
            {"orchestrator_pipeline/reports/"},
        )

    def test_fuera_del_directorio_sigue_fuera(self) -> None:
        assert not scope_gate.flt_scope_covers("src/other.py", {"reports/"})
        assert not scope_gate.flt_scope_covers(
            "scripts/other.py", {"scripts/check_publication_gate.py"}
        )

    def test_barra_invertida_y_punto_slash_se_normalizan(self) -> None:
        assert scope_gate.flt_scope_covers(
            ".\\orchestrator_pipeline\\reports\\x.md",
            {"orchestrator_pipeline/reports/"},
        )
        assert scope_gate.flt_scope_covers("./reports/a.md", {"reports/"})

    def test_entry_sin_slash_final_no_es_directorio(self) -> None:
        # Decision estrecha: solo el bullet con '/' final es directorio.
        # Un 'reports' sin slash exige match exacto (no prefix), como antes.
        assert not scope_gate.flt_scope_covers("reports/a.md", {"reports"})
        assert scope_gate.flt_scope_covers("reports", {"reports"})


def _gate589(root: Path, bullets: list[str], changed: list[str]) -> dict:
    """Build the WOT-2026-589a scope gate fixture and evaluate it.

    Before: receive a temporary repository root, raw FLT bullets, and changes.
    During: resolve the changed files and invoke the production scope gate.
    After: return the complete gate result.
    """
    content = "## Files Likely Touched\n" + "\n".join(
        f"- `{bullet}`" for bullet in bullets
    )
    return scope_gate.check_scope_gate(
        content,
        {str((root / item).resolve()) for item in changed},
        set(),
        parse_files_likely_touched_fn=lambda value, **kwargs: (
            scope_gate.parse_files_likely_touched(value, project_root=root, **kwargs)
        ),
        project_root=root,
    )


class TestFltCarpeta589a:
    """WOT-2026-589a directory FLT behavior and all scope-gate projections."""

    def test_589a_gate_carpeta_cubre_lo_de_dentro(self, tmp_path: Path) -> None:
        """Before: FLT declares reports/. During: two nested files change.
        After: both files are covered and no scope diagnostics are emitted.
        """
        root = tmp_path.resolve()
        result = _gate589(root, ["reports/"], ["reports/a.md", "reports/sub/b.md"])
        assert result["valid"] is True
        assert result["out_of_scope"] == set()
        assert result["missing_from_diff"] == set()
        assert result["warnings"] == []
        assert result["covered_files"] == {
            str((root / "reports/a.md").resolve()),
            str((root / "reports/sub/b.md").resolve()),
        }

    def test_589a_controlador_pasa_la_raiz(self, tmp_path: Path, monkeypatch) -> None:
        """Before: controller uses a temporary project root. During: run its gate.
        After: a file below the declared directory is accepted.
        """
        import agent_controller

        root = tmp_path.resolve()
        content = "## Files Likely Touched\n- `reports/`\n"
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", root)
        result = agent_controller.check_scope_gate(
            content, {str((root / "reports/a.md").resolve())}, set()
        )
        assert result["valid"] is True
        assert result["out_of_scope"] == set()

    def test_589a_carpeta_sin_cambios_es_ausente(self, tmp_path: Path) -> None:
        """Before: declared folders may be untouched. During: evaluate three cases.
        After: missing, invalid, and empty-diff results match the contract.
        """
        root = tmp_path.resolve()
        first = _gate589(root, ["reports/", "src/a.py"], ["src/a.py"])
        assert first["missing_from_diff"] == {str((root / "reports").resolve())}
        assert first["valid"] is True
        assert first["warnings"] == [
            "Partial scope coverage: 1 of 2 declared files touched"
        ]
        second = _gate589(root, ["reports/"], ["docs/z.md"])
        assert second["valid"] is False
        assert second["blocked_reason"] is not None
        assert second["missing_from_diff"] == {str((root / "reports").resolve())}
        assert second["out_of_scope"] == {str((root / "docs/z.md").resolve())}
        third = _gate589(root, ["reports/"], [])
        assert third["valid"] is False
        assert third["missing_from_diff"] == {str((root / "reports").resolve())}

    def test_589a_aviso_parcial_cuenta_entradas(self, tmp_path: Path) -> None:
        """Before: one folder and two files are declared. During: only two entries touch.
        After: the warning counts declared entries, not files under a folder.
        """
        root = tmp_path.resolve()
        result = _gate589(
            root,
            ["reports/", "src/a.py", "docs/z.md"],
            ["reports/1.md", "reports/2.md", "reports/3.md", "src/a.py"],
        )
        assert result["warnings"] == [
            "Partial scope coverage: 2 of 3 declared files touched"
        ]

    @pytest.mark.parametrize(
        ("folder", "file"),
        [
            ("scripts/a/", "scripts/ab.py"),
            ("scripts/a/", "scripts/a.py"),
            ("reports/", "reports_extra/x.md"),
            ("reports/", "otra/reports/x.md"),
        ],
    )
    def test_589a_nombre_parecido_no_se_cubre(
        self, tmp_path: Path, folder: str, file: str
    ) -> None:
        """Before: a similarly named path is changed. During: compare with and without root.
        After: the directory predicate and gate reject the path completely.
        """
        root = tmp_path.resolve()
        assert not scope_gate.flt_scope_covers(file, {folder})
        assert not scope_gate.flt_scope_covers(file, {folder}, repo_root=root)
        result = _gate589(root, [folder], [file])
        assert result["out_of_scope"] == {str((root / file).resolve())}

    @pytest.mark.parametrize(
        "form",
        [
            "./",
            "/",
            ".",
            ".//",
            "././",
            "..",
            "../",
            "../otra/",
            "sub/../",
            "sub/../b/",
            "<raiz>",
            "<padre>",
        ],
    )
    def test_589a_la_raiz_no_tapa_nada(self, tmp_path: Path, form: str) -> None:
        """Before: a root-like FLT form is supplied. During: test three changed files.
        After: no file is covered in any supported path representation.
        """
        root = tmp_path.resolve()
        raw = (
            root.as_posix() + "/"
            if form == "<raiz>"
            else root.parent.as_posix() + "/"
            if form == "<padre>"
            else form
        )
        files = ["top.py", "sub/x.py", "b/x.py"]
        for file in files:
            assert not scope_gate.flt_scope_covers(file, {raw})
            assert not scope_gate.flt_scope_covers(file, {raw}, repo_root=root)
            assert not scope_gate.flt_scope_covers(
                str((root / file).resolve()), {raw}, repo_root=root
            )
        result = _gate589(root, [raw], files)
        assert result["out_of_scope"] == {
            str((root / file).resolve()) for file in files
        }
        assert result["valid"] is False

    def test_589a_carpeta_absoluta_de_dentro_si_cubre(self, tmp_path: Path) -> None:
        """Before: an absolute child folder is declared. During: compare relative/absolute files.
        After: only the child folder is covered, and only with a repository root.
        """
        root = tmp_path.resolve()
        folder = root.as_posix() + "/sub/"
        assert scope_gate.flt_scope_covers("sub/x.py", {folder}, repo_root=root)
        assert scope_gate.flt_scope_covers(
            str((root / "sub/x.py").resolve()), {folder}, repo_root=root
        )
        assert not scope_gate.flt_scope_covers("b/x.py", {folder}, repo_root=root)
        assert not scope_gate.flt_scope_covers("sub/x.py", {folder})

    def test_589a_sin_barra_es_igualdad_exacta(self, tmp_path: Path) -> None:
        """Before: a non-path token and an exact path are declared. During: test child/exact.
        After: reports is ignored, the child is outside, and the exact path matches itself.
        """
        root = tmp_path.resolve()
        content = "## Files Likely Touched\n- `reports`\n"
        assert (
            scope_gate.parse_files_likely_touched(content, project_root=root) == set()
        )
        assert not scope_gate.flt_scope_covers("docs/reports/a.md", {"docs/reports"})
        assert not scope_gate.flt_scope_covers(
            "docs/reports/a.md", {"docs/reports"}, repo_root=root
        )
        result = _gate589(root, ["docs/reports"], ["docs/reports/a.md"])
        assert result["out_of_scope"] == {str((root / "docs/reports/a.md").resolve())}
        assert scope_gate.flt_scope_covers("docs/reports", {"docs/reports"})

    @pytest.mark.parametrize(
        ("token", "file"),
        [
            ("scripts/*.py", "scripts/x.py"),
            ("scripts/*/", "scripts/sub/x.py"),
            ("*/", "scripts/x.py"),
        ],
    )
    def test_589a_comodin_no_se_expande(
        self, tmp_path: Path, token: str, file: str
    ) -> None:
        """Before: an FLT wildcard-like token is declared. During: test one file.
        After: the token remains literal and does not cover the file.
        """
        root = tmp_path.resolve()
        assert not scope_gate.flt_scope_covers(file, {token})
        assert not scope_gate.flt_scope_covers(file, {token}, repo_root=root)
        result = _gate589(root, [token], [file])
        assert result["out_of_scope"] == {str((root / file).resolve())}

    @pytest.mark.parametrize(
        # Los nombres evitan duplicados al normalizar las barras del nodeid.
        "token",
        ["reports\\", ".\\reports\\", "./reports/", "reports//"],
        ids=[
            "contrabarra_final",
            "punto_contrabarra",
            "punto_barra",
            "doble_barra",
        ],
    )
    def test_589a_barra_de_windows_y_punto_barra(
        self, tmp_path: Path, token: str
    ) -> None:
        """Before: the same directory uses separator variants. During: cover two spellings.
        After: both files are accepted and the gate has no outside files.
        """
        root = tmp_path.resolve()
        assert scope_gate.flt_scope_covers("reports/a.md", {token})
        assert scope_gate.flt_scope_covers("reports/a.md", {token}, repo_root=root)
        assert scope_gate.flt_scope_covers(".\\reports\\a.md", {token})
        assert scope_gate.flt_scope_covers(".\\reports\\a.md", {token}, repo_root=root)
        result = _gate589(root, [token], ["reports/a.md"])
        assert result["out_of_scope"] == set()
        assert result["missing_from_diff"] == set()
        assert result["valid"] is True

    def test_589a_carpeta_nueva_entera_cuenta_como_tocada(self, tmp_path: Path) -> None:
        """Before: git reports a new directory as one untracked entry. During: run the gate.
        After: the directory entry counts as touched and both predicate forms cover it.
        """
        from tests.test_pre_handoff_guard import init_git_repo

        repo = tmp_path / "repo"
        init_git_repo(repo)
        (repo / "nueva").mkdir()
        (repo / "nueva/a.txt").write_text("a")
        (repo / "nueva/b.txt").write_text("b")
        cambios = scope_gate.get_changed_files(
            project_root=repo.resolve(), motor_root=None
        )
        assert cambios == {str((repo / "nueva").resolve())}
        result = _gate589(repo.resolve(), ["nueva/"], ["nueva"])
        assert result["valid"] is True
        assert result["out_of_scope"] == set()
        assert result["missing_from_diff"] == set()
        assert scope_gate.flt_scope_covers("nueva", {"nueva/"})
        assert scope_gate.flt_scope_covers("nueva/", {"nueva/"})
        assert scope_gate.flt_scope_covers(
            str((repo / "nueva").resolve()), {"nueva/"}, repo_root=repo
        )

    def test_589a_un_enlace_no_ensancha(self, tmp_path: Path) -> None:
        """Before: symlinked files and folders point inside or outside the repository.
        During: compare raw changed paths against directory FLT entries.
        After: symlinks never widen scope to their resolved targets.
        """
        root = tmp_path / "repo"
        (root / "reports").mkdir(parents=True)
        (root / "real").mkdir()
        (root / "real/x.py").write_text("x")
        (root / "src").mkdir()
        sibling = tmp_path / "sibling"
        sibling.mkdir()
        (sibling / "x.py").write_text("x")
        try:
            os.symlink(root / "reports/x.py", root / "src/ln.py")
            os.symlink(root / "real", root / "enlace", target_is_directory=True)
            os.symlink(sibling, root / "sale", target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symbolic links are unavailable")
        assert not scope_gate.flt_scope_covers(
            "src/ln.py", {"reports/"}, repo_root=root
        )
        assert not scope_gate.flt_scope_covers("real/x.py", {"enlace/"}, repo_root=root)
        assert not scope_gate.flt_scope_covers(
            str((root / "real/x.py").absolute()), {"enlace/"}, repo_root=root
        )
        assert not scope_gate.flt_scope_covers("sale/x.py", {"sale/"}, repo_root=root)
        assert scope_gate.flt_scope_covers("reports/x.py", {"reports/"}, repo_root=root)

    def test_589a_los_extractores_no_cambian(self, tmp_path: Path) -> None:
        """Before: both sections contain a directory token. During: call both extractors.
        After: each returns the same resolved directory path as before.
        """
        root = tmp_path.resolve()
        content = "## Files Likely Touched\n- `reports/`\n\n## Forbidden Surfaces\n- `reports/`\n"
        expected = {str((root / "reports").resolve())}
        assert (
            scope_gate.parse_files_likely_touched(content, project_root=root)
            == expected
        )
        assert (
            scope_gate.parse_forbidden_surfaces(content, project_root=root) == expected
        )


@pytest.mark.parametrize(
    ("body", "authority", "motor", "destino"),
    [
        ("### repo_motor\n- reports/", None, {"reports/"}, set()),
        ("### repo_destino\n- reports/", None, set(), {"reports/"}),
        ("### otro\n- reports/", None, set(), set()),
        ("- reports/", None, {"reports/"}, {"reports/"}),
        ("- reports/", "repo_motor", {"reports/"}, set()),
        ("- reports/", "repo_destino", set(), {"reports/"}),
        ("- src/a.py\n\nreports/ no se toca", None, set(), set()),
        ("- `reports/` (aclaracion)", None, {"reports/"}, {"reports/"}),
        ("* reports/", None, {"reports/"}, {"reports/"}),
    ],
)
def test_589a_n1_carpetas_por_repo(
    body: str, authority: str | None, motor: set[str], destino: set[str]
) -> None:
    """Before: a plan declares directory bullets in several FLT forms.
    During: classify those bullets by repository authority and subsection.
    After: only the expected raw directory tokens are returned.
    """
    metadata = f"- **delivery_authority:** {authority}\n" if authority else ""
    content = f"## Metadata\n{metadata}\n## Files Likely Touched\n{body}\n"
    assert scope_gate.flt_directory_tokens(content, target="motor") == motor, (
        "[n1] motor directory tokens mismatch"
    )
    assert scope_gate.flt_directory_tokens(content, target="destino") == destino, (
        "[n1] destino directory tokens mismatch"
    )


def test_589a_n2_misma_raiz() -> None:
    """Before: a same-root plan has one valid and one unknown subsection.
    During: request both repository views and an invalid target.
    After: the valid directory belongs to both views and invalid input fails.
    """
    content = "## Files Likely Touched\n### repo_motor\n- reports/\n\n### otro\n- docs/"
    assert scope_gate.flt_directory_tokens(content, target="motor", same_root=True) == {
        "reports/"
    }, "[n2] same-root motor directory mismatch"
    assert scope_gate.flt_directory_tokens(
        content, target="destino", same_root=True
    ) == {"reports/"}, "[n2] same-root destino directory mismatch"
    with pytest.raises(ValueError, match="Unknown FLT directory target"):
        scope_gate.flt_directory_tokens(content, target="x")


@pytest.mark.parametrize(
    ("body", "covered"),
    [
        ("### repo_motor\n- reports/", False),
        ("- src/a.py\n\nreports/ no se toca", False),
        ("### repo_destino\n- reports/", True),
    ],
)
def test_589a_n3_control_de_alcance_respeta_el_repo(
    tmp_path: Path, body: str, covered: bool
) -> None:
    """Before: one destination file is changed under a declared or prose path.
    During: evaluate the production scope gate against the destination root.
    After: only the destination declaration covers the file.
    """
    root = tmp_path.resolve()
    content = f"## Files Likely Touched\n{body}\n"
    result = scope_gate.check_scope_gate(
        content,
        {str((root / "reports/a.md").resolve())},
        set(),
        parse_files_likely_touched_fn=lambda value, **kwargs: (
            scope_gate.parse_files_likely_touched(value, project_root=root, **kwargs)
        ),
        project_root=root,
    )
    expected = set() if covered else {str((root / "reports/a.md").resolve())}
    assert result["out_of_scope"] == expected, (
        "[n3] scope gate repository coverage mismatch"
    )
