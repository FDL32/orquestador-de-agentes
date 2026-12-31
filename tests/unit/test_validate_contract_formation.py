#!/usr/bin/env python
"""
Tests for scripts/validate_contract_formation.py.

Before: Requires scripts/validate_contract_formation.py and fixture files
        in tests/fixtures/contract_formation/{valid,invalid}/.
During: Runs each validation function against known-good and known-bad fixtures.
After: Reports pass/fail per test case.
"""

import hashlib
import json
from pathlib import Path

import pytest
import scripts.validate_contract_formation as _validator
from scripts.validate_contract_formation import (
    TICKET_REQUIRED,
    VResult,
    _detect,
    main,
    validate_contract_gap,
    validate_plan_graph,
    validate_repo_charter,
    validate_ticket_contracts,
)

from tests._espera import TOPE_COLGADO_S


FIXTURES = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "contract_formation"
)
VALID = FIXTURES / "valid"
INVALID = FIXTURES / "invalid"


# ===========================================================================
# _detect helper
# ===========================================================================


class TestDetect:
    def test_charter_by_filename(self):
        assert _detect(str(VALID / "repo_charter.md")) == "charter"

    def test_plan_graph_by_filename(self):
        assert _detect(str(VALID / "plan_graph.md")) == "plan_graph"

    def test_ticket_contracts_by_filename(self):
        assert _detect(str(VALID / "ticket_contracts.md")) == "ticket_contracts"

    def test_unknown_filename(self) -> None:
        """Files without a recognised name or content fall back to unknown."""
        t = FIXTURES / "valid"
        # The content-heuristic fallback matches `repo_charter.md` because
        # it contains "Product Intent" and "OBJ-", so create a synthetic
        # path that has neither hint in its name.
        p = t / "readme.md"
        if not p.exists():
            p.write_text("Not a contract artifact.")
        assert _detect(str(p)) == "unknown"
        p.unlink()


# ===========================================================================
# repo_charter
# ===========================================================================


class TestValidateRepoCharter:
    def test_valid_charter_passes(self):
        res = VResult()
        validate_repo_charter(str(VALID / "repo_charter.md"), res)
        assert res.ok, f"Valid charter should pass, got {len(res.errors)} errors"

    def test_invalid_charter_fails(self):
        res = VResult()
        validate_repo_charter(
            str(INVALID / "repo_charter_missing_failure_modes.md"), res
        )
        assert not res.ok, "Invalid charter should fail"
        errors_by_field = {e.field_: e.reason for e in res.errors}
        assert any("failure_modes" in k for k in errors_by_field), (
            "Should report missing failure_modes"
        )

    def test_invalid_reports_both_failure_modes_and_checklist(self):
        res = VResult()
        validate_repo_charter(
            str(INVALID / "repo_charter_missing_failure_modes.md"), res
        )
        fields = [e.field_ for e in res.errors]
        assert any("OBJ-001" in f for f in fields), "Should mention OBJ-001"
        assert any("Non-Goals" in f for f in fields), "Should mention Non-Goals"
        assert any("Negative Audit Checklist" in f for f in fields), (
            "Should mention Negative Audit Checklist"
        )

    def test_error_format_includes_file_and_revalidate(self):
        res = VResult()
        validate_repo_charter(
            str(INVALID / "repo_charter_missing_failure_modes.md"), res
        )
        for err in res.errors:
            rendered = err.render()
            assert "ERROR | file=" in rendered
            assert (
                "revalidate: python scripts/validate_contract_formation.py" in rendered
            )


# ===========================================================================
# plan_graph
# ===========================================================================


class TestValidatePlanGraph:
    def test_valid_plan_graph_passes(self):
        res = VResult()
        validate_plan_graph(str(VALID / "plan_graph.md"), res)
        assert res.ok, f"Valid plan_graph should pass, got {len(res.errors)} errors"

    def test_missing_impact_simulation_fails(self):
        res = VResult()
        content = (
            "## PLAN-001 -- Example\n\nNo impact simulation here.\n"
            "--shared_dependencies: none\n"
        )
        f = FIXTURES / "invalid" / "tmp_no_impact.md"
        f.write_text(content)
        validate_plan_graph(str(f), res)
        assert not res.ok
        fields = [e.field_ for e in res.errors]
        assert any("Impact Simulation" in ff for ff in fields)
        f.unlink()

    def test_missing_plan_blocks_fails(self):
        res = VResult()
        content = "# Not a plan graph\n\nNo PLAN- blocks at all.\n"
        f = FIXTURES / "invalid" / "tmp_no_plan_blocks.md"
        f.write_text(content)
        validate_plan_graph(str(f), res)
        assert not res.ok
        fields = [e.field_ for e in res.errors]
        assert any("PLAN-*" in ff for ff in fields)
        f.unlink()

    def test_error_mentions_shared_dependencies(self):
        res = VResult()
        f = FIXTURES / "invalid" / "tmp_no_shared.md"
        f.write_text("## PLAN-001 -- Solo\n\nNo common dependencies clause.\n")
        validate_plan_graph(str(f), res)
        assert not res.ok
        fields = [e.field_ for e in res.errors]
        assert any("shared_dependencies" in ff for ff in fields)
        f.unlink()

    # ---- WOT-2026-007g: paralelizable strict validation ----

    def test_invalid_paralelizable_free_text_fails(self, tmp_path):
        """'no -- unico plan' concatenated to the value is rejected."""
        content = (
            "## PLAN-001 -- Example\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | no -- unico plan |\n"
            "\n"
            "## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "paralelizable_free_text.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        assert not res.ok
        fields = [(e.field_, e.reason) for e in res.errors]
        assert any("paralelizable" in fld for fld, _ in fields), (
            "Should report invalid paralelizable value"
        )
        reasons = [r for _, r in fields if "paralelizable" in _]
        assert any("no -- unico plan" in r for r in reasons), (
            "Error must mention the invalid value"
        )

    def test_valid_paralelizable_yes_passes(self, tmp_path):
        content = (
            "## PLAN-001 -- Example\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | yes |\n"
            "\n"
            "## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "paralelizable_yes.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        paralelizable_errors = [e for e in res.errors if "paralelizable" in e.field_]
        assert len(paralelizable_errors) == 0, (
            f"yes should be valid, got: {paralelizable_errors}"
        )

    # ---- WOT-2026-025v: terminal PLAN blocks are exempt from paralelizable/shared_deps ----

    def _terminal_block(self, marker: str) -> str:
        """A PLAN block whose header carries a terminal marker, with n/a
        paralelizable and NO shared_dependencies -- both legitimate for a
        cancelled/not-pursued/blocked plan with no operational surface."""
        return (
            f"## PLAN-013B-002 -- [{marker}]\n\n"
            "- sin superficie operativa.\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-013B-002 | [CANCELADO] sin superficie | n/a | n/a | ninguna | n/a |\n"
            "\n"
            "## Forbidden Surfaces\n\nN/A\n\n"
            "## Merge Regression Audit\n\nN/A\n"
        )

    def test_terminal_cancelado_block_na_is_exempt(self, tmp_path):
        """MUTATION rama A: bloque terminal [CANCELADO] con n/a -> exit 0 (exento)."""
        f = tmp_path / "terminal_cancelado.md"
        f.write_text(
            self._terminal_block("CANCELADO / ABSORBED por PLAN-011I-001"),
            encoding="utf-8",
        )
        res = VResult()
        validate_plan_graph(str(f), res)
        offending = [
            e
            for e in res.errors
            if "paralelizable" in e.field_ or "shared_dep" in e.field_
        ]
        assert not offending, (
            f"terminal block must be exempt from paralelizable/shared_deps, got: "
            f"{[(e.field_, e.reason) for e in offending]}"
        )

    def test_terminal_not_pursued_block_na_is_exempt(self, tmp_path):
        """[NOT-PURSUED] tambien exime."""
        f = tmp_path / "terminal_not_pursued.md"
        f.write_text(self._terminal_block("NOT-PURSUED"), encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        offending = [
            e
            for e in res.errors
            if "paralelizable" in e.field_ or "shared_dep" in e.field_
        ]
        assert not offending, f"[NOT-PURSUED] must be exempt, got {offending}"

    def test_terminal_blocked_final_block_na_is_exempt(self, tmp_path):
        """[BLOCKED-FINAL] tambien exime."""
        f = tmp_path / "terminal_blocked_final.md"
        f.write_text(self._terminal_block("BLOCKED-FINAL"), encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        offending = [
            e
            for e in res.errors
            if "paralelizable" in e.field_ or "shared_dep" in e.field_
        ]
        assert not offending, f"[BLOCKED-FINAL] must be exempt, got {offending}"

    def test_live_family_not_exempted_by_terminal_child(self, tmp_path):
        """Codex-FS: un bloque VIVO PLAN-013D-001 con n/a NO se exime solo porque
        exista un hermano terminal PLAN-013B-002 [CANCELADO]. La exencion es por
        id EXACTO, nunca por familia PLAN-013."""
        content = (
            "## PLAN-013B-002 -- [CANCELADO / ABSORBED]\n\n- terminal.\n\n"
            "## PLAN-013D-001 -- Bloque vivo (misma familia 013)\n\n"
            "- superficie real.\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|-----------|------------|---------------|\n"
            "| PLAN-013B-002 | [CANCELADO] | n/a | n/a | ninguna | n/a |\n"
            "| PLAN-013D-001 | a.py | none | ninguno | serializar | n/a |\n"
            "\n## Forbidden Surfaces\n\nN/A\n\n## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "live_family.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        para = [e for e in res.errors if "paralelizable" in e.field_]
        # the LIVE 013D-001 row must still error; the terminal 013B-002 must not.
        assert any("PLAN-013D-001" in e.field_ for e in para), (
            f"live 013D-001 with n/a must still error; got {[e.field_ for e in para]}"
        )
        assert not any("PLAN-013B-002" in e.field_ for e in para), (
            "terminal 013B-002 must be exempt"
        )

    def test_live_family_missing_shared_dep_still_errors(self, tmp_path):
        """Codex-FS finding 1 (shared_dep path): un bloque VIVO PLAN-013D-001 que
        OMITE shared_dependencies debe dar ERROR, aunque exista un hermano terminal
        PLAN-013B-002. La exencion NO se propaga por familia."""
        content = (
            "## PLAN-013B-002 -- [CANCELADO / ABSORBED]\n\n- terminal, sin shared_dep.\n\n"
            "## PLAN-013D-001 -- Bloque vivo misma familia, SIN shared_dep\n\n"
            "- superficie real pero olvida declarar dependencias.\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto | Mitigacion | Paralelizable |\n"
            "|------|---|---|---|---|---|\n"
            "| PLAN-013D-001 | a.py | none | ninguno | serializar | yes |\n"
            "\n## Forbidden Surfaces\n\nN/A\n\n## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "live_family_no_shared.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        shd = [e for e in res.errors if "shared_dep" in e.field_]
        assert shd, (
            "a LIVE family block missing shared_dependencies must ERROR even with a "
            "terminal sibling (exemption must not propagate by family prefix)"
        )

    def test_lowercase_terminal_header_still_exempts(self, tmp_path):
        """Codex-FS finding 3: header en minusculas debe eximir igual (case-norm)."""
        content = (
            "## plan-013b-002 -- [cancelado / absorbed]\n\n- terminal.\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|-----------|------------|---------------|\n"
            "| plan-013b-002 | [cancelado] | n/a | n/a | ninguna | n/a |\n"
            "\n## Forbidden Surfaces\n\nN/A\n\n## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "lower_terminal.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        offending = [
            e
            for e in res.errors
            if "paralelizable" in e.field_ or "shared_dep" in e.field_
        ]
        assert not offending, f"lowercase terminal header must exempt, got {offending}"

    def test_lookalike_marker_not_exempted(self, tmp_path):
        """Codex-FS findings 6/7: 'NO-CANCELADO' / 'CANCELADO-PARCIAL' NO son
        terminales (allowlist EXACTA del primer token, no substring)."""
        for fake in ("NO-CANCELADO", "CANCELADO-PARCIAL", "XBLOCKED-FINALY"):
            content = (
                f"## PLAN-013B-002 -- [{fake}]\n\n- no realmente terminal.\n\n"
                "## Impact Simulation\n\n"
                "| Plan | Superficies | Shared deps | Conflicto | Mitigacion | Paralelizable |\n"
                "|------|-------------|------------|-----------|------------|---------------|\n"
                "| PLAN-013B-002 | x | none | ninguno | serializar | n/a |\n"
                "\n## Forbidden Surfaces\n\nN/A\n\n## Merge Regression Audit\n\nN/A\n"
            )
            f = tmp_path / f"fake_{fake}.md"
            f.write_text(content, encoding="utf-8")
            res = VResult()
            validate_plan_graph(str(f), res)
            para = [e for e in res.errors if "paralelizable" in e.field_]
            assert para, f"lookalike marker '{fake}' must NOT exempt (still ERROR)"

    def test_nonterminal_block_na_still_errors(self, tmp_path):
        """MUTATION rama B: bloque NO-terminal con n/a -> exit 1 (sigue ERROR).

        Aisla que la exencion mira el ESTADO del header, no que apaga el check:
        un plan VIVO no puede esconderse tras 'n/a'.
        """
        content = (
            "## PLAN-001 -- Example (vivo, sin marker terminal)\n\n"
            "- superficie operativa real.\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | n/a |\n"
            "\n"
            "## Forbidden Surfaces\n\nN/A\n\n"
            "## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "nonterminal_na.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        para_errors = [e for e in res.errors if "paralelizable" in e.field_]
        assert para_errors, (
            "a LIVE (non-terminal) block with n/a paralelizable must still ERROR"
        )

    def test_valid_paralelizable_no_passes(self, tmp_path):
        content = (
            "## PLAN-001 -- Example\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | no |\n"
            "\n"
            "## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "paralelizable_no.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        paralelizable_errors = [e for e in res.errors if "paralelizable" in e.field_]
        assert len(paralelizable_errors) == 0

    def test_valid_paralelizable_after_plan_passes(self, tmp_path):
        content = (
            "## PLAN-001 -- Example\n\n"
            "## PLAN-002 -- Dep\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | yes |\n"
            "| PLAN-002 | b.py | none | lock conflict | wait | after PLAN-001 |\n"
            "\n"
            "## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "paralelizable_after_plan.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        paralelizable_errors = [e for e in res.errors if "paralelizable" in e.field_]
        assert len(paralelizable_errors) == 0, (
            f"after PLAN-001 should be valid, got: {paralelizable_errors}"
        )

    def test_valid_paralelizable_after_plan_002_passes(self, tmp_path):
        content = (
            "## PLAN-001 -- First\n\n"
            "## PLAN-002 -- Second\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | yes |\n"
            "| PLAN-002 | b.py | none | lock conflict | wait | after PLAN-002 |\n"
            "\n"
            "## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "paralelizable_after_plan_002.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        paralelizable_errors = [e for e in res.errors if "paralelizable" in e.field_]
        assert len(paralelizable_errors) == 0

    def test_paralelizable_with_parallelism_notes_column_passes(self, tmp_path):
        """parallelism_notes as a separate column must not interfere with
        Paralelizable validation (WOT-2026-007g review, MEDIUM blocker)."""
        content = (
            "## PLAN-001 -- First\n\n"
            "## PLAN-002 -- Second\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable | parallelism_notes |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|-------------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | yes | unico plan |\n"
            "| PLAN-002 | b.py | none | lock conflict | wait | after PLAN-001 | depende de PLAN-001 |\n"
            "\n"
            "## Merge Regression Audit\n\nN/A\n"
        )
        f = tmp_path / "parallelism_notes_col.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        paralelizable_errors = [e for e in res.errors if "paralelizable" in e.field_]
        assert len(paralelizable_errors) == 0, (
            f"parallelism_notes column must not cause false positives, "
            f"got: {paralelizable_errors}"
        )

    # ---- WOT-2026-007g: Merge Regression Audit ----

    def test_missing_merge_regression_audit_fails(self, tmp_path):
        content = (
            "## PLAN-001 -- Example\n\n"
            "## Impact Simulation\n\n"
            "| Plan | Superficies | Shared deps | Conflicto esperado | Mitigacion | Paralelizable |\n"
            "|------|-------------|------------|--------------------|-------------|---------------|\n"
            "| PLAN-001 | a.py | none | ninguno | serializar | no |\n"
            "\n"
            "## Forbidden Surfaces\n\nN/A\n"
        )
        f = tmp_path / "no_merge_audit.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_plan_graph(str(f), res)
        assert not res.ok
        fields = [e.field_ for e in res.errors]
        assert any("Merge Regression Audit" in ff for ff in fields), (
            "Should report missing Merge Regression Audit section"
        )


# ===========================================================================
# ticket_contracts
# ===========================================================================


class TestValidateTicketContracts:
    def test_valid_ticket_contracts_passes(self):
        res = VResult()
        validate_ticket_contracts(str(VALID / "ticket_contracts.md"), res)
        assert res.ok, (
            f"Valid ticket_contracts should pass, got {len(res.errors)} errors"
        )

    def test_invalid_ticket_contracts_fails(self):
        res = VResult()
        validate_ticket_contracts(
            str(INVALID / "ticket_contracts_missing_fields.md"), res
        )
        assert not res.ok, "Invalid ticket_contracts should fail"

    def test_error_mentions_missing_status(self):
        res = VResult()
        validate_ticket_contracts(
            str(INVALID / "ticket_contracts_missing_fields.md"), res
        )
        fields = [e.field_ for e in res.errors]
        assert any("status" in f for f in fields), "Should report missing status"

    def test_error_mentions_forbidden_surfaces(self):
        res = VResult()
        validate_ticket_contracts(
            str(INVALID / "ticket_contracts_missing_fields.md"), res
        )
        fields = [e.field_ for e in res.errors]
        assert any("Forbidden Surfaces" in f for f in fields)

    def test_error_mentions_stop_conditions(self):
        res = VResult()
        validate_ticket_contracts(
            str(INVALID / "ticket_contracts_missing_fields.md"), res
        )
        fields = [e.field_ for e in res.errors]
        assert any("STOP conditions" in f for f in fields)

    def test_error_mentions_contract_gap_behavior(self):
        res = VResult()
        validate_ticket_contracts(
            str(INVALID / "ticket_contracts_missing_fields.md"), res
        )
        fields = [e.field_ for e in res.errors]
        assert any("CONTRACT_GAP" in f for f in fields)


# ===========================================================================
# contract_gap
# ===========================================================================


class TestValidateContractGap:
    def test_valid_gap_passes(self):
        res = VResult()
        content = (
            "- **ticket_id:** T-001\n"
            "- **gap_type:** premise_false\n"
            "- **description:** something\n"
            "- **evidence:** log output\n"
            "- **requested_resolution:** reopen\n"
        )
        f = FIXTURES / "invalid" / "tmp_gap_valid.md"
        f.write_text(content)
        validate_contract_gap(str(f), res)
        assert res.ok, f"Valid gap should pass, got {len(res.errors)} errors"
        f.unlink()

    def test_invalid_gap_fails(self):
        res = VResult()
        content = "# CG-001\n\nMissing all required fields.\n"
        f = FIXTURES / "invalid" / "tmp_gap_invalid.md"
        f.write_text(content)
        validate_contract_gap(str(f), res)
        assert not res.ok
        f.unlink()

    def test_gap_errors_include_field_name(self):
        res = VResult()
        content = "# CG-001\n\nMissing all fields.\n"
        f = FIXTURES / "invalid" / "tmp_gap_errors.md"
        f.write_text(content)
        validate_contract_gap(str(f), res)
        field_names = {e.field_ for e in res.errors}
        assert "ticket_id" in field_names
        assert "gap_type" in field_names
        f.unlink()


# ===========================================================================
# main() CLI
# ===========================================================================


class TestMainCLI:
    def test_cli_valid_files_exit_zero(self):
        from scripts.validate_contract_formation import main

        rc = main(
            [
                "--charter",
                str(VALID / "repo_charter.md"),
                "--plan",
                str(VALID / "plan_graph.md"),
                "--tickets",
                str(VALID / "ticket_contracts.md"),
            ]
        )
        assert rc == 0, "CLI with valid files should exit 0"

    def test_cli_invalid_files_exit_one(self):
        from scripts.validate_contract_formation import main

        rc = main(
            [
                "--charter",
                str(INVALID / "repo_charter_missing_failure_modes.md"),
                "--tickets",
                str(INVALID / "ticket_contracts_missing_fields.md"),
            ]
        )
        assert rc == 1, "CLI with invalid files should exit 1"

    def test_cli_no_args_prints_help(self):
        from scripts.validate_contract_formation import main

        rc = main([])
        assert rc == 0, "No args should print help and exit 0"

    def test_cli_missing_file_reports_error(self):
        from scripts.validate_contract_formation import main

        rc = main(["--charter", "/nonexistent/path.md"])
        assert rc == 1, "Missing file should exit 1"

    def test_cli_auto_detect_from_file_args(self):
        from scripts.validate_contract_formation import main

        rc = main(
            [
                str(VALID / "repo_charter.md"),
                str(VALID / "plan_graph.md"),
                str(VALID / "ticket_contracts.md"),
            ]
        )
        assert rc == 0, "Auto-detect should work for valid files"

    def test_cli_gap_good(self):
        from scripts.validate_contract_formation import main

        content = "- **ticket_id:** T-001\n- **gap_type:** premise_false\n- **description:** x\n- **evidence:** y\n- **requested_resolution:** z\n"
        f = FIXTURES / "invalid" / "tmp_gap_cli.md"
        f.write_text(content)
        rc = main(["--gap", str(f)])
        assert rc == 0
        f.unlink()

    def test_cli_gap_bad(self):
        from scripts.validate_contract_formation import main

        f = FIXTURES / "invalid" / "tmp_gap_cli_bad.md"
        f.write_text("# only\n")
        rc = main(["--gap", str(f)])
        assert rc == 1
        f.unlink()

    def test_revalidate_command_in_error_output(self, capsys):
        """Every error includes the revalidate command for self-service gates."""
        from scripts.validate_contract_formation import main

        main(
            [
                "--tickets",
                str(INVALID / "ticket_contracts_missing_fields.md"),
            ]
        )
        captured = capsys.readouterr()
        assert (
            "revalidate: python scripts/validate_contract_formation.py" in captured.out
        )


# ===========================================================================
# Canonical template regression + new required fields
# (WOT-2026-007c independent review follow-up)
# ===========================================================================

TEMPLATES = (
    Path(__file__).resolve().parents[2] / "docs" / "contract_formation" / "templates"
)

_COMPLETE_TICKET_LINES = [
    "## T-OK-001 -- complete contract",
    "- **status:** frozen",
    "- **Objective-Link:** OBJ-001",
    "- **Plan-Link:** PLAN-001",
    "- **Premise:** the repo is in a known state",
    "- **Premise Re-check (read-only):** run a read-only command",
    "- **Context Baseline Evidence:** git_head, validate_result, generated_at",
    "- **Forbidden Surfaces:** no extra surfaces",
    "- **DoD:** ruff passes and tests are green",
    "- **STOP conditions:** stop and escalate if blocked",
    "- **CONTRACT_GAP behavior:** emit CG file and block",
    "- **Builder clarification budget:** 0",
    # WOT-2026-055e: un contrato frozen debe MOSTRAR que consulto el archive.
    "",
    "| DoD-item | consulta | hits | conclusion |",
    "|---|---|---|---|",
    "| ruff+tests | archive observations 2026-08 2844b3a | 1 | reusar barrera |",
]
_COMPLETE_TICKET = chr(10).join(_COMPLETE_TICKET_LINES) + chr(10)


class TestCanonicalTemplates:
    """The validator must not reject the canonical templates the motor publishes.

    This is the regression barrier requested in the WOT-2026-007c review: if a
    template field is renamed (e.g. requested_resolution -> action) or the
    validator drifts away from the published contract, these tests break.
    """

    def test_charter_template_passes(self):
        res = VResult()
        validate_repo_charter(str(TEMPLATES / "repo_charter.md"), res)
        assert res.ok, (
            f"charter template must pass, got {[e.field_ for e in res.errors]}"
        )

    def test_gap_template_passes(self):
        res = VResult()
        validate_contract_gap(str(TEMPLATES / "contract_gap.md"), res)
        assert res.ok, f"gap template must pass, got {[e.field_ for e in res.errors]}"

    def test_ticket_template_passes(self):
        res = VResult()
        validate_ticket_contracts(str(TEMPLATES / "ticket_contract.md"), res)
        assert res.ok, (
            f"ticket template must pass, got {[e.field_ for e in res.errors]}"
        )

    def test_gap_template_uses_requested_resolution(self):
        text = (TEMPLATES / "contract_gap.md").read_text(encoding="utf-8")
        assert "requested_resolution" in text, (
            "canonical gap template field drifted; validator GAP_REQUIRED must follow"
        )

    def test_plan_graph_template_passes(self):
        """The canonical plan_graph template must pass the updated validator
        (WOT-2026-007g: paralelizable strict values + Merge Regression Audit)."""
        res = VResult()
        validate_plan_graph(str(TEMPLATES / "plan_graph.md"), res)
        assert res.ok, (
            f"plan_graph template must pass, got {[e.field_ for e in res.errors]}"
        )


class TestNewRequiredTicketFields:
    """Premise Re-check and Context Baseline are DoD-required per WOT-2026-007c.

    A barrier test: an otherwise-complete contract that drops one of these fields
    must fail. Without the field in TICKET_REQUIRED, these tests would not fail.
    """

    def _write(self, tmp_path, content):
        f = tmp_path / "ticket.md"
        f.write_text(content, encoding="utf-8")
        return f

    def test_complete_ticket_passes(self, tmp_path):
        res = VResult()
        sample_sha = next(iter(_real_archive_shas().values()))
        content = _COMPLETE_TICKET.replace("2844b3a", sample_sha)
        f = self._write(tmp_path, content)
        validate_ticket_contracts(str(f), res)
        assert res.ok, (
            f"complete ticket must pass, got {[e.field_ for e in res.errors]}"
        )

    def test_missing_premise_recheck_fails(self, tmp_path):
        content = _COMPLETE_TICKET.replace(
            "- **Premise Re-check (read-only):** run a read-only command", ""
        )
        res = VResult()
        f = self._write(tmp_path, content)
        validate_ticket_contracts(str(f), res)
        assert any("Premise Re-check" in e.field_ for e in res.errors), (
            "must report missing Premise Re-check"
        )

    def test_missing_context_baseline_fails(self, tmp_path):
        content = _COMPLETE_TICKET.replace(
            "- **Context Baseline Evidence:** git_head, validate_result, generated_at",
            "",
        )
        res = VResult()
        f = self._write(tmp_path, content)
        validate_ticket_contracts(str(f), res)
        assert any("Context Baseline" in e.field_ for e in res.errors), (
            "must report missing Context Baseline"
        )


# ===========================================================================
# Vocabulario de estados terminales (WOT: cierre de sesion 2026-07-15)
# El validador NO mantiene su propia lista de terminales: la deriva de la UNICA
# autoridad bus/state_machine.py. Un contrato terminal exige campos y traza de cierre.
# ===========================================================================


class TestTerminalStatusVocabulary:
    def _block(self, tid: str, status: str, *, extra: str = "") -> str:
        # bloque MINIMO: solo ticket_id + status (+ extra). Sin campos-vivos.
        return f"## {tid}\n\n- **ticket_id:** {tid}\n- **status:** {status}\n{extra}"

    def _run(self, block: str):
        from scripts.validate_contract_formation import _chk_ticket

        res = VResult()
        _chk_ticket(block, "T-X-001", "f.md", res)
        return [e.field_ for e in res.errors]

    def test_terminal_vocab_comes_from_authority(self):
        # El conjunto terminal del validador == la autoridad, no una lista propia.
        from bus.state_machine import terminal_state_strings
        from scripts.validate_contract_formation import STATUS_TERMINAL

        for s in terminal_state_strings(include_legacy=True):
            assert s.lower() in STATUS_TERMINAL, f"{s} deberia ser terminal"
        # los tres honestos y el legacy
        assert {"completed", "superseded", "blocked_final", "closed"} <= STATUS_TERMINAL

    def test_terminal_with_evidence_still_requires_fields(self):
        # completed + Evidence -> exige los diez campos no status.
        block = self._block(
            "T-X-001", "completed", extra="- **Evidence:** commit:abc1234"
        )
        assert self._run(block) == [fld for fld in TICKET_REQUIRED if fld != "status"]

    def test_terminal_without_trace_fails(self):
        # completed SIN closed:/Evidence: -> closure_trace (no dejar huerfanos).
        block = self._block("T-X-001", "completed")
        fields = self._run(block)
        assert any("closure_trace" in f for f in fields), fields

    def test_superseded_and_blocked_final_accepted(self):
        fields = "\n".join(
            f"- **{fld}:** N/A (motivo)" for fld in TICKET_REQUIRED if fld != "status"
        )
        for st in ("superseded", "blocked-final", "blocked_final"):
            block = self._block(
                "T-X-001", st, extra=f"- **closed:** 2026-06-21\n{fields}"
            )
            assert self._run(block) == [], (
                f"{st} deberia ser un terminal valido con traza"
            )

    def test_live_status_still_requires_full_checklist(self):
        # frozen (vivo) sin campos -> exige el checklist completo (regresion guard).
        block = self._block("T-X-001", "frozen")
        fields = self._run(block)
        assert any("Premise" in f for f in fields)
        assert any("DoD" in f for f in fields)

    def test_missing_status_still_requires_checklist(self):
        # sin status NO es un cierre legitimo -> sigue exigiendo campos (el bug que
        # el refactor introdujo y este test bloquea).
        block = "## T-X-001\n\n- **ticket_id:** T-X-001\n- **Objective-Link:** OBJ-1\n"
        fields = self._run(block)
        assert any("status" in f for f in fields)
        assert any("DoD" in f for f in fields), "sin status debe seguir pidiendo DoD"

    def test_unknown_status_rejected(self):
        block = self._block("T-X-001", "absorbed", extra="- **Evidence:** x")
        fields = self._run(block)
        assert any("status" in f for f in fields), (
            "un estado fuera de vocabulario falla"
        )


class TestTicketIdNotMutilatedByCharClass:
    r"""El ID del ticket llega ENTERO al reporte de error (F-3, traspaso 2026-08-05).

    Que protege
    -----------
    `validate_ticket_contracts` capturaba el ID con `[A-Z][A-Z0-9_\-]+\b`, clase
    que EXCLUYE minusculas. Con un sufijo en minuscula -- que es la convencion de
    este repo (`WOT-2026-047w`, `CTL-2026-013a`) -- el `\b` retrocede hasta el
    ultimo guion y el ID se reporta MUTILADO:

        '## CTL-2026-013a' -> 'CTL-2026-'      (medido antes del fix)
        '## WOT-2026-047w' -> 'WOT-2026-'      (afecta tambien al prefijo propio)

    Por que NO es cosmetico: ese `tid` se usa como identificador en el mensaje de
    error, asi que N tickets distintos de la misma familia colapsan en la MISMA
    etiqueta. Reportado desde el destino Crear_Texto_LLM: 17/17 errores decian
    `CTL-2026-` pelado y ninguno identificaba su ticket. El baseline solo era
    utilizable por CONTEO, nunca por etiqueta.

    Origen del hallazgo: la sesion del destino propuso una causa (truncado
    deliberado a family form en :336-338) que era FALSA -- ese truncado existe,
    pero solo para PLAN-IDs. Una lente lo refuto y la causa real resulto ser la
    clase de caracteres. El sintoma era real; el mecanismo, no.
    """

    def _tids(self, content: str, tmp_path):
        f = tmp_path / "tickets.md"
        f.write_text(content, encoding="utf-8")
        res = VResult()
        validate_ticket_contracts(str(f), res)
        return [e.field_ for e in res.errors] + [str(e) for e in res.errors]

    def test_lowercase_suffix_id_is_reported_whole(self, tmp_path):
        """Un ID con sufijo en minuscula no puede llegar cortado al reporte."""
        content = "## CTL-2026-013a\n\n- **Status:** pending\n"
        blob = " ".join(self._tids(content, tmp_path))
        assert "CTL-2026-013a" in blob, (
            "el ID se reporto MUTILADO: la clase de caracteres excluye minusculas, "
            f"asi que dos tickets de la misma familia colapsan en la misma etiqueta. blob={blob[:200]!r}"
        )

    def test_two_sibling_tickets_do_not_collapse(self, tmp_path):
        """El fallo REAL: dos tickets distintos indistinguibles en el reporte."""
        content = (
            "## CTL-2026-013a\n\n- **Status:** pending\n\n"
            "## CTL-2026-013e\n\n- **Status:** pending\n"
        )
        blob = " ".join(self._tids(content, tmp_path))
        assert "CTL-2026-013a" in blob and "CTL-2026-013e" in blob, (
            "dos tickets hermanos colapsan en la misma etiqueta: el reporte no "
            f"permite saber CUAL falla. blob={blob[:200]!r}"
        )

    def test_uppercase_suffix_still_works(self, tmp_path):
        """Control de no-regresion: el caso que YA funcionaba sigue igual."""
        content = "## CTL-2026-013A\n\n- **Status:** pending\n"
        blob = " ".join(self._tids(content, tmp_path))
        assert "CTL-2026-013A" in blob

    def test_double_letter_suffix_not_mutilated(self, tmp_path):
        """Bucle L800 (codex #1 + BA06): sufijo de DOS letras tambien entero.

        No hay ids asi en el repo hoy (la convencion es `NNNx`, una letra), pero
        la version anterior del fix los mutilaba a `CTL-2026` y el defecto habria
        vuelto en silencio el dia que apareciera uno.
        """
        content = "## CTL-2026-013ab\n\n- **Status:** pending\n"
        blob = " ".join(self._tids(content, tmp_path))
        assert "CTL-2026-013ab" in blob, f"sufijo doble mutilado. blob={blob[:200]!r}"

    def test_lowercase_in_the_middle_not_mutilated(self, tmp_path):
        """Bucle L800 (codex #2): minuscula en MEDIO del id, no solo al final."""
        content = "## CTL-2026-a13\n\n- **Status:** pending\n"
        blob = " ".join(self._tids(content, tmp_path))
        assert "CTL-2026-a13" in blob, (
            f"minuscula interna mutilada. blob={blob[:200]!r}"
        )

    def test_extra_segment_after_lowercase_suffix(self, tmp_path):
        """Bucle L800 (codex #3): un segmento posterior no corta el id."""
        content = "## CTL-2026-013a-01\n\n- **Status:** pending\n"
        blob = " ".join(self._tids(content, tmp_path))
        assert "CTL-2026-013a-01" in blob, (
            f"segmento posterior perdido. blob={blob[:200]!r}"
        )

    def test_uppercase_prose_heading_is_not_a_ticket(self, tmp_path):
        """Bucle L800 (BA06 #2 + codex #6): `## TODO` NO es un ticket.

        Defecto PREEXISTENTE, no introducido por este fix: el regex antiguo
        tambien aceptaba `TODO`/`API`/`JSON` como ids y emitia checklist de
        campos obligatorios contra ellos. Se cierra exigiendo un DIGITO en el id.
        """
        content = (
            "## T-REAL-001\n\n- **Status:** pending\n\n"
            "## TODO\n\n- nota suelta de prosa.\n\n"
            "## API\n\n- otra nota.\n"
        )
        blob = " ".join(self._tids(content, tmp_path))
        assert "T-REAL-001" in blob, "el ticket real deberia seguir validandose"
        assert "TODO" not in blob and " API" not in blob, (
            f"un encabezado de prosa en mayusculas se trato como ticket. blob={blob[:300]!r}"
        )


# ---------------------------------------------------------------------------
# WOT-2026-055e: la MEMORIA como ENTRADA de un contrato frozen.
# ROJO MEDIDO 2026-08-27: un contrato `status: frozen` SIN matriz de consulta
# al archive validaba rc=0. El corpus portable existe (215 entradas en
# .agent/runtime/memory/archive/observations.YYYY-MM.jsonl) y nada obligaba a
# mirarlo antes de congelar.
# ---------------------------------------------------------------------------

_FROZEN_BASE_FIELDS = (
    "- **Objective-Link:** OBJ-1\n"
    "- **Plan-Link:** PLAN-1\n"
    "- **Premise:** algo\n"
    "- **Premise Re-check:** algo\n"
    "- **Context Baseline:** algo\n"
    "- **Forbidden Surfaces:** ninguna\n"
    "- **DoD:** (a) cosa (b) otra cosa\n"
    "- **STOP conditions:** algo\n"
    "- **CONTRACT_GAP:** none\n"
    "- **Builder clarification:** none\n"
)

_MATRIX_OK = (
    "\n| DoD-item | consulta | hits | conclusion |\n"
    "|---|---|---|---|\n"
    "| (a) | archive observations 2026-08 2844b3a | 3 | reusar patron |\n"
)


def _ticket_block(tid: str, status: str, extra: str = "") -> str:
    return f"## {tid}\n\n**status:** {status}\n{_FROZEN_BASE_FIELDS}{extra}"


def _errors_for(tmp_path, content: str) -> list[str]:
    path = tmp_path / "ticket_contract_x.md"
    path.write_text(content, encoding="utf-8")
    res = VResult()
    validate_ticket_contracts(str(path), res)
    return [f"{e.field_}::{e.reason}" for e in res.errors]


class TestFrozenMemoryConsultation055e:
    def test_frozen_sin_matriz_es_error(self, tmp_path):
        """ROJO del ticket: congelar sin consultar la memoria."""
        errors = _errors_for(tmp_path, _ticket_block("WOT-2026-900x", "frozen"))
        assert any("memory_matrix" in e for e in errors), errors

    def test_frozen_con_matriz_y_hash_valido_pasa(self, tmp_path):
        sample_sha = next(iter(_real_archive_shas().values()))
        matrix = _MATRIX_OK.replace("2844b3a", sample_sha)
        errors = _errors_for(tmp_path, _ticket_block("WOT-2026-900v", "frozen", matrix))
        assert errors == [], errors

    def test_frozen_con_hash_truncado_es_error(self, tmp_path):
        matrix = _MATRIX_OK.replace("2844b3a", "2844b3")
        errors = _errors_for(tmp_path, _ticket_block("WOT-2026-900t", "frozen", matrix))
        assert any("memory_archive_hash" in e for e in errors), errors
        assert any("6 chars" in e for e in errors), errors

    def test_draft_sin_matriz_no_se_le_exige(self, tmp_path):
        """CONTROL NEGATIVO: la exigencia es SOLO para frozen."""
        errors = _errors_for(tmp_path, _ticket_block("WOT-2026-900d", "draft"))
        assert not any("memory_" in e for e in errors), errors

    def test_el_ano_del_nombre_de_fichero_no_es_el_hash(self, tmp_path):
        """FALSO POSITIVO MEDIDO: `observations.2026-08` ofrece `2026` (hex

        valido, 4 chars) ANTES que el sha real. Quedarse con la PRIMERA
        coincidencia rechazaba un contrato correcto por 'hash truncado'.
        """
        errors = _errors_for(
            tmp_path, _ticket_block("WOT-2026-900y", "frozen", _MATRIX_OK)
        )
        assert not any("2026" in e and "truncado" in e for e in errors), errors

    def test_matriz_solo_cabecera_no_cuenta_como_consulta(self, tmp_path):
        """Una tabla sin filas de datos no es una consulta."""
        empty = "\n| DoD-item | consulta | hits | conclusion |\n|---|---|---|---|\n"
        errors = _errors_for(tmp_path, _ticket_block("WOT-2026-900z", "frozen", empty))
        assert any("memory_matrix" in e for e in errors), errors


# ---------------------------------------------------------------------------
# WOT-2026-060p: la matriz de memoria de los contratos frozen se satisface con
# datos falsos => el hash DEBE corresponder a un archive real.
# ---------------------------------------------------------------------------
# El set canonico de SHAs validos se resuelve al importar el modulo (modulo
# level: _ARCHIVE_VALID_SHAS). Los tests deben usar hashes que existan en el
# motor real (git log -1 de los observations.YYYY-MM.jsonl).


def _real_archive_shas():
    """Before: locate the current motor archive and its validator module.

    During: read the current Git commit and the latest archive commit per file.
    After: return twelve-character archive SHAs or skip without Git history.
    """
    import subprocess
    from pathlib import Path

    motor = Path(__file__).resolve().parents[2]
    validator_file = Path(_validator.__file__).resolve()
    assert validator_file.is_relative_to(motor), (
        f"validator is outside the expected motor root: {validator_file}"
    )
    archive_dir = motor / ".agent" / "runtime" / "memory" / "archive"
    result = {}
    try:
        history = subprocess.run(
            ["git", "-C", str(motor), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=TOPE_COLGADO_S,
        )
    except FileNotFoundError:
        pytest.skip("git is not available")
    if history.returncode != 0:
        pytest.skip("the motor has no accessible Git history")

    for archive_file in archive_dir.glob("observations.*.jsonl"):
        relative = archive_file.relative_to(motor)
        output = subprocess.run(
            ["git", "-C", str(motor), "log", "-1", "--format=%H", "--", str(relative)],
            capture_output=True,
            text=True,
            timeout=TOPE_COLGADO_S,
        )
        if output.returncode == 0 and output.stdout.strip():
            result[archive_file.name] = output.stdout.strip()[:12]
    assert result, "Git history has no archive SHA"
    return result


def test_real_archive_shas_handles_git_history_outcomes(monkeypatch):
    """Before: replace Git calls with controlled history outcomes.

    During: require skips only for missing or failed Git history and a red
        assertion for successful Git calls with empty archive output.
    After: verify that empty history cannot silently pass or skip.
    """
    import subprocess
    from types import SimpleNamespace

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    with pytest.raises(pytest.skip.Exception):
        _real_archive_shas()

    def missing_git(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", missing_git)
    with pytest.raises(pytest.skip.Exception):
        _real_archive_shas()

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
    )
    try:
        with pytest.raises(AssertionError):
            _real_archive_shas()
    except pytest.skip.Exception as exc:
        pytest.fail(f"empty Git output must fail instead of skip: {exc}")


class TestFrozenMemoryArchiveHashReal(TestFrozenMemoryConsultation055e):
    """WOT-2026-060p: el hash de la matriz debe corresponder a un archive real.

    Hereda los tests de TestFrozenMemoryConsultation055e que prueban las reglas
    generales de la matriz (frozen sin matriz es error, etc.). A los añade la
    capa de verificacion contra el archive REAL del motor.
    """

    def test_frozen_con_hash_inexistente_falla(self, tmp_path):
        """MUTACION: un hash inexistente (no es commit de ningun archive) ->
        ROJO. El validador deja de aceptar cualquier sha corto valido."""
        # `2026` es hex valido (4 chars) pero ademas NO corresponde a ningun
        # archive real. Tambien `abcdef123456` (12 chars) que es hex valido
        # pero no es commit real de los archives del motor.
        matrix = (
            "\n| DoD-item | consulta | hits | conclusion |\n"
            "|---|---|---|---|\n"
            "| (a) | archive observations 2026-08 abcdef123456 | 3 | reusar patron |\n"
        )
        errors = _errors_for(tmp_path, _ticket_block("WOT-2026-900p", "frozen", matrix))
        assert any("memory_archive_hash" in e for e in errors), errors

    def test_frozen_con_hash_real_pasa(self, tmp_path):
        """A real archive hash is accepted by the frozen ticket validator.

        The SHA comes from Git history in the current motor. Missing Git
        history is skipped by the helper with an explicit reason.
        """
        shas = _real_archive_shas()
        sample_name, sample_sha = next(iter(shas.items()))
        matrix = (
            f"\n| DoD-item | consulta | hits | conclusion |\n"
            "|---|---|---|---|\n"
            f"| (a) | archive {sample_name} {sample_sha} | 3 | reusar patron |\n"
        )
        errors = _errors_for(tmp_path, _ticket_block("WOT-2026-900q", "frozen", matrix))
        assert errors == [], errors


TERMINAL_FIELDS_081B = [field for field in TICKET_REQUIRED if field != "status"]


class TestTerminalFieldsAndPlanLink081b:
    """Cover terminal N/A declarations and Plan-Link cross-checks for WOT-2026-081b."""

    def _terminal_block(
        self,
        status: str = "completed",
        values: dict[str, str] | None = None,
        *,
        bold: bool = True,
        trace: bool = True,
    ) -> str:
        lines = [
            "# Ticket Contracts",
            "",
            "## T-081B-001",
            "",
            f"- **status:** {status}",
        ]
        if trace:
            lines.append("Evidence: commit:abc1234")
        if values is not None:
            for field in TERMINAL_FIELDS_081B:
                label = f"**{field}:**" if bold else f"{field}:"
                lines.append(f"{label} {values[field]}")
        return "\n".join(lines) + "\n"

    def _live_block(
        self, status: str = "review", *, plan_link: str = "PLAN-0001"
    ) -> str:
        values = {field: "valor" for field in TERMINAL_FIELDS_081B}
        values["Plan-Link"] = plan_link
        lines = [
            "# Ticket Contracts",
            "",
            "## T-081B-001",
            "",
            f"- **status:** {status}",
        ]
        lines.extend(
            f"- **{field}:** {values[field]}" for field in TERMINAL_FIELDS_081B
        )
        return "\n".join(lines) + "\n"

    def _write_plan(self, tmp_path: Path) -> Path:
        path = tmp_path / "plan_graph.md"
        path.write_text(
            "## PLAN-0001: ejemplo\n\n"
            "shared_dependencies: none\n\n"
            "## Impact Simulation\n\n"
            "| plan | superficies | shared | conflicto | paralelizable |\n"
            "|---|---|---|---|---|\n"
            "| PLAN-0001 | a | none | no | no |\n\n"
            "## Forbidden Surfaces\n"
            "x\n\n"
            "## Merge Regression Audit\n"
            "x",
            encoding="utf-8",
        )
        return path

    def _run_main(
        self,
        tmp_path: Path,
        capsys,
        content: str,
        *,
        with_plan: bool = False,
        positional: bool = False,
    ) -> tuple[int, str, Path]:
        tickets = tmp_path / "ticket_contracts.md"
        tickets.write_text(content, encoding="utf-8")
        if positional:
            plan = self._write_plan(tmp_path)
            rc = main([str(tickets), str(plan)])
        elif with_plan:
            plan = self._write_plan(tmp_path)
            rc = main(["--tickets", str(tickets), "--plan", str(plan)])
        else:
            rc = main(["--tickets", str(tickets)])
        return rc, capsys.readouterr().out, tickets

    def _fields(self, tickets: Path, plan_ids: set[str] | None = None) -> list[str]:
        res = VResult()
        validate_ticket_contracts(str(tickets), res, plan_ids)
        return [error.field_ for error in res.errors]

    def test_terminal_evidence_missing_fields_reports_exact_ten(self, tmp_path, capsys):
        """Require exactly the ten non-status fields on a terminal with evidence."""
        assert len(TERMINAL_FIELDS_081B) == 10
        rc, output, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=None)
        )
        assert rc == 1
        assert self._fields(tickets) == TERMINAL_FIELDS_081B
        assert all(field in output for field in TERMINAL_FIELDS_081B)

    def test_terminal_without_trace_reports_trace_then_ten_fields(
        self, tmp_path, capsys
    ):
        """Report closure_trace before the ten missing terminal fields."""
        rc, _, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=None, trace=False)
        )
        assert rc == 1
        assert self._fields(tickets) == ["closure_trace", *TERMINAL_FIELDS_081B]

    @pytest.mark.parametrize("bold", [True, False])
    def test_terminal_traced_na_fields_pass_with_or_without_bold(
        self, tmp_path, capsys, bold
    ):
        """Accept ten non-empty N/A reasons with either field syntax."""
        values = {field: "N/A (motivo)" for field in TERMINAL_FIELDS_081B}
        rc, output, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=values, bold=bold)
        )
        assert rc == 0
        assert "ERRORS:" not in output
        assert self._fields(tickets) == []

    @pytest.mark.parametrize("field", TERMINAL_FIELDS_081B)
    def test_terminal_empty_na_reports_only_that_field(self, tmp_path, capsys, field):
        """Reject an empty N/A reason even when prose repeats the field name."""
        values = {name: "N/A (motivo)" for name in TERMINAL_FIELDS_081B}
        values[field] = "N/A ()"
        block = self._terminal_block(values=values) + f"Nota: {field}\n"
        rc, output, tickets = self._run_main(tmp_path, capsys, block)
        assert rc == 1
        assert self._fields(tickets) == [field]
        assert field in output

    @pytest.mark.parametrize("empty_value", ["N/A", "N/A()", "N/A (   )", "N/A --"])
    def test_terminal_other_empty_na_forms_fail(self, tmp_path, capsys, empty_value):
        """Reject N/A forms whose reason has no letter or digit."""
        values = {field: "N/A (motivo)" for field in TERMINAL_FIELDS_081B}
        values["Objective-Link"] = empty_value
        rc, _, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=values)
        )
        assert rc == 1
        assert self._fields(tickets) == ["Objective-Link"]

    def test_terminal_valid_then_empty_na_still_fails(self, tmp_path, capsys):
        """Make an empty repeated declaration prevail over a valid declaration."""
        values = {field: "N/A (motivo)" for field in TERMINAL_FIELDS_081B}
        block = self._terminal_block(values=values)
        block += "Objective-Link: N/A ()\n"
        rc, _, tickets = self._run_main(tmp_path, capsys, block)
        assert rc == 1
        assert self._fields(tickets) == ["Objective-Link"]

    def test_terminal_na_reason_without_parentheses_passes(self, tmp_path, capsys):
        """Accept a non-empty N/A reason without parentheses."""
        values = {field: "N/A (motivo)" for field in TERMINAL_FIELDS_081B}
        values["Objective-Link"] = "N/A -- motivo sin parentesis"
        rc, _, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=values)
        )
        assert rc == 0
        assert self._fields(tickets) == []

    def test_terminal_na_reason_without_space_passes(self, tmp_path, capsys):
        """Accept N/A(motivo) as a non-empty declaration."""
        values = {field: "N/A (motivo)" for field in TERMINAL_FIELDS_081B}
        values["Objective-Link"] = "N/A(motivo)"
        rc, _, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=values)
        )
        assert rc == 0
        assert self._fields(tickets) == []

    @pytest.mark.parametrize(
        ("empty_field", "other_field"),
        [("Premise", "Premise Re-check"), ("Premise Re-check", "Premise")],
    )
    def test_premise_fields_are_matched_exactly(
        self, tmp_path, capsys, empty_field, other_field
    ):
        """Keep Premise and Premise Re-check declarations distinct."""
        values = {field: "N/A (motivo)" for field in TERMINAL_FIELDS_081B}
        values[empty_field] = "N/A ()"
        values[other_field] = "N/A (motivo)"
        rc, _, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=values)
        )
        assert rc == 1
        assert self._fields(tickets) == [empty_field]

    @pytest.mark.parametrize("status", ["review", "frozen"])
    def test_live_plan_link_missing_id_fails(self, tmp_path, capsys, status):
        """Reject a missing Plan-Link id for review and frozen contracts."""
        block = self._live_block(status=status, plan_link="PLAN-9999")
        if status == "frozen":
            block = block + _MATRIX_OK
        rc, output, tickets = self._run_main(tmp_path, capsys, block, with_plan=True)
        assert rc == 1
        assert "Plan-Link" in output and "PLAN-9999" in output
        assert [
            field
            for field in self._fields(tickets, {"PLAN-0001"})
            if field == "Plan-Link"
        ] == ["Plan-Link"]

    def test_positional_contracts_before_plan_still_cross_check(self, tmp_path, capsys):
        """Cross-check Plan-Link when positional files arrive in reverse order."""
        rc, output, tickets = self._run_main(
            tmp_path,
            capsys,
            self._live_block(plan_link="PLAN-9999"),
            positional=True,
        )
        assert rc == 1
        assert "Plan-Link" in output and "PLAN-9999" in output
        assert self._fields(tickets, {"PLAN-0001"}).count("Plan-Link") == 1

    def test_plan_graph_fixture_is_clean(self, tmp_path, capsys):
        """Validate the minimal PLAN-0001 graph without contract errors."""
        plan = self._write_plan(tmp_path)
        assert main(["--plan", str(plan)]) == 0
        assert "0 errors" in capsys.readouterr().out

    def test_existing_plan_link_id_passes(self, tmp_path, capsys):
        """Accept a Plan-Link id present in the plan graph."""
        rc, output, tickets = self._run_main(
            tmp_path, capsys, self._live_block(), with_plan=True
        )
        assert rc == 0
        assert "ERRORS:" not in output
        assert self._fields(tickets, {"PLAN-0001"}) == []

    def test_plan_link_without_plan_preserves_current_behavior(self, tmp_path, capsys):
        """Skip Plan-Link cross-checking when no plan graph is supplied."""
        rc, output, tickets = self._run_main(
            tmp_path, capsys, self._live_block(plan_link="PLAN-9999")
        )
        assert rc == 0
        assert "ERRORS:" not in output
        assert self._fields(tickets) == []

    def test_minimal_draft_without_plan_link_passes_with_plan(self, tmp_path, capsys):
        """Keep the minimal draft branch valid without Plan-Link."""
        block = (
            "# Ticket Contracts\n\n## T-081B-001\n\n"
            "- **status:** draft\n"
            "**ticket_id:** T-081B-001\n"
            "**Premise:** pending\n"
            "**DoD:** pending\n"
            "**Depende de:** none\n"
        )
        rc, output, tickets = self._run_main(tmp_path, capsys, block, with_plan=True)
        assert rc == 0
        assert "ERRORS:" not in output
        assert self._fields(tickets) == []

    def test_legacy_draft_plan_link_is_cross_checked(self, tmp_path, capsys):
        """Cross-check a legacy complete draft before its accepted return."""
        rc, output, tickets = self._run_main(
            tmp_path,
            capsys,
            self._live_block(status="draft", plan_link="PLAN-9999"),
            with_plan=True,
        )
        assert rc == 1
        assert "Plan-Link" in output and "PLAN-9999" in output
        assert [
            field
            for field in self._fields(tickets, {"PLAN-0001"})
            if field == "Plan-Link"
        ] == ["Plan-Link"]

    def test_minimal_draft_plan_link_is_cross_checked(self, tmp_path, capsys):
        """Cross-check a minimal draft that explicitly declares Plan-Link."""
        block = (
            "# Ticket Contracts\n\n## T-081B-001\n\n"
            "- **status:** draft\n"
            "**ticket_id:** T-081B-001\n"
            "**Premise:** pending\n"
            "**DoD:** pending\n"
            "**Depende de:** none\n"
            "Plan-Link: PLAN-9999\n"
        )
        rc, output, tickets = self._run_main(tmp_path, capsys, block, with_plan=True)
        assert rc == 1
        assert "Plan-Link" in output and "PLAN-9999" in output
        assert self._fields(tickets, {"PLAN-0001"}) == ["Plan-Link"]

    @pytest.mark.parametrize(
        "plan_link",
        ["N/A (antes PLAN-9999)", "- (PLAN-9999)", "PLAN-0001 (antes PLAN-9999)"],
    )
    def test_plan_link_explanations_do_not_create_ids(
        self, tmp_path, capsys, plan_link
    ):
        """Ignore plan ids that occur after a non-id prefix or trailing text."""
        rc, output, tickets = self._run_main(
            tmp_path, capsys, self._live_block(plan_link=plan_link), with_plan=True
        )
        assert rc == 0
        assert "ERRORS:" not in output
        assert self._fields(tickets, {"PLAN-0001"}) == []

    def test_multiple_plan_link_ids_report_only_missing_ids(self, tmp_path, capsys):
        """Report each missing Plan-Link id while accepting PLAN-0001."""
        block = self._live_block(plan_link="`PLAN-0001`, PLAN-9999 y PLAN-8888")
        rc, output, tickets = self._run_main(tmp_path, capsys, block, with_plan=True)
        assert rc == 1
        assert "PLAN-9999" in output and "PLAN-8888" in output
        assert "PLAN-0001" not in output
        assert self._fields(tickets, {"PLAN-0001"}) == ["Plan-Link", "Plan-Link"]

    def test_plan_link_suffix_is_not_trimmed(self, tmp_path, capsys):
        """Treat a suffixed Plan-Link id as a distinct missing id."""
        rc, output, tickets = self._run_main(
            tmp_path, capsys, self._live_block(plan_link="PLAN-0001-B"), with_plan=True
        )
        assert rc == 1
        assert "PLAN-0001-B" in output
        assert self._fields(tickets, {"PLAN-0001"}) == ["Plan-Link"]

    def test_plan_link_colon_outside_bold_is_cross_checked(self, tmp_path, capsys):
        """Cross-check Plan-Link when its colon is outside the bold label."""
        block = self._live_block().replace(
            "- **Plan-Link:** PLAN-0001", "* **Plan-Link**: PLAN-9999"
        )
        rc, output, tickets = self._run_main(tmp_path, capsys, block, with_plan=True)
        assert rc == 1
        assert "PLAN-9999" in output
        assert self._fields(tickets, {"PLAN-0001"}) == ["Plan-Link"]

    def test_terminal_plan_link_is_not_cross_checked(self, tmp_path, capsys):
        """Do not cross-check Plan-Link on a terminal contract."""
        values = {field: "N/A (motivo)" for field in TERMINAL_FIELDS_081B}
        values["Plan-Link"] = "PLAN-9999"
        rc, output, tickets = self._run_main(
            tmp_path, capsys, self._terminal_block(values=values), with_plan=True
        )
        assert rc == 0
        assert "Plan-Link" not in output
        assert self._fields(tickets, {"PLAN-0001"}) == []

    def test_live_empty_na_preserves_textual_presence(self, tmp_path, capsys):
        """Keep live contracts valid when a present field says N/A ()."""
        block = self._live_block().replace(
            "- **Objective-Link:** valor", "- **Objective-Link:** N/A ()"
        )
        assert "**Objective-Link:** N/A ()" in block
        rc, output, tickets = self._run_main(tmp_path, capsys, block)
        assert rc == 0
        assert "ERRORS:" not in output
        assert self._fields(tickets) == []


TERMINAL_FIELDS_081F = [field for field in TICKET_REQUIRED if field != "status"]


class TestInheritedTerminals081f:
    """Cover inheritance lists for terminal contract formation."""

    def _terminal(
        self,
        ticket_id: str = "T-081F-001",
        *,
        include_title: bool = True,
        status: str = "completed",
        trace: bool = True,
        complete: bool = False,
        prose: str = "texto base",
    ) -> str:
        lines: list[str] = []
        if include_title:
            lines.extend(["# Ticket Contracts", ""])
        lines.extend([f"## {ticket_id}", "", f"- **status:** {status}"])
        if trace:
            lines.append("- closed: 2026-01-01")
        lines.append(prose)
        if complete:
            lines.extend(
                f"- **{field}:** N/A (motivo)" for field in TERMINAL_FIELDS_081F
            )
        return "\n".join(lines) + "\n"

    def _write(
        self, tmp_path: Path, content: str, name: str = "ticket_contracts.md"
    ) -> Path:
        path = tmp_path / name
        path.write_bytes(content.encode("utf-8"))
        return path

    def _list(self, tickets: Path) -> Path:
        return tickets.with_suffix(".heredados.json")

    def _output_parts(
        self, output: str
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        lines = output.splitlines()
        errors = [line for line in lines if line.startswith("ERROR ")]
        contracts = [line for line in lines if "| ticket=" in line]
        totals = [line for line in lines if "| heredados: " in line]
        helps = [line for line in lines if line.startswith("AYUDA:")]
        return errors, contracts, totals, helps

    def _inherit(self, tickets: Path, capsys) -> tuple[int, str]:
        rc = main(["--heredar-terminales", str(tickets)])
        return rc, capsys.readouterr().out

    def _validate(self, tickets: Path, capsys) -> tuple[int, str]:
        rc = main(["--tickets", str(tickets)])
        return rc, capsys.readouterr().out

    def test_081f_without_list_reports_ten_errors(self, tmp_path: Path, capsys) -> None:
        """Report all ten missing fields when no inheritance list exists."""
        tickets = self._write(tmp_path, self._terminal())
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert sum(line.startswith("ERROR ") for line in output.splitlines()) == 10
        assert sum(line.startswith("AVISO") for line in output.splitlines()) == 0
        assert all(field in output for field in TERMINAL_FIELDS_081F)

    def test_081f_create_list_has_expected_digest_and_only_incomplete_terminal(
        self, tmp_path: Path, capsys
    ) -> None:
        """Create one entry for the incomplete terminal, not for complete or live tickets."""
        literal = (
            "## T-081F-001\n\n- **status:** completed\n- closed: 2026-01-01\ntexto base"
        )
        incomplete = literal + "\n"
        content = (
            incomplete
            + self._terminal("T-081F-002", include_title=False, complete=True)
            + self._terminal("T-081F-003", include_title=False, status="review")
        )
        tickets = self._write(tmp_path, content)
        rc, output = self._inherit(tickets, capsys)
        expected = {
            "version": 1,
            "heredados": [
                {
                    "id": "T-081F-001",
                    "sha256": hashlib.sha256(literal.encode("utf-8")).hexdigest(),
                }
            ],
        }
        assert rc == 0
        assert json.loads(self._list(tickets).read_text(encoding="utf-8")) == expected
        assert "T-081F-001" in output
        assert all(field in output for field in TERMINAL_FIELDS_081F)
        assert "1 contrato(s), 10 campo(s) heredado(s)" in output
        assert "T-081F-002" not in output and "T-081F-003" not in output

    def test_081f_list_inherits_rewritten_incomplete_terminal(
        self, tmp_path: Path, capsys
    ) -> None:
        """Consume the matching list entry and report one exact notice."""
        incomplete = self._terminal("T-081F-001", include_title=False)
        content = (
            incomplete
            + self._terminal("T-081F-002", include_title=False, complete=True)
            + self._terminal("T-081F-003", include_title=False, status="review")
        )
        tickets = self._write(tmp_path, content)
        self._inherit(tickets, capsys)
        tickets.write_bytes(incomplete.encode("utf-8"))
        rc, output = self._validate(tickets, capsys)
        notice = (
            f"AVISO | file={tickets} | ticket=T-081F-001 | heredado: "
            f"{', '.join(TERMINAL_FIELDS_081F)}"
        )
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 0
        assert "OK:" in output
        assert errors == []
        assert contracts == [notice]
        assert totals == [
            f"AVISO | file={tickets} | heredados: 10 campo(s) en 1 contrato(s)"
        ]
        assert output.splitlines()[-1] == totals[0]
        assert helps == []

    def test_081f_new_incomplete_terminal_is_not_inherited(
        self, tmp_path: Path, capsys
    ) -> None:
        """Reject a new terminal while the historical one remains inherited."""
        old = self._terminal("T-081F-001")
        tickets = self._write(tmp_path, old)
        self._inherit(tickets, capsys)
        tickets.write_bytes(
            (old + self._terminal("T-081F-004", include_title=False)).encode("utf-8")
        )
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 1
        assert len(errors) == 10
        assert all("T-081F-004" in line for line in errors)
        assert all("T-081F-001" not in line for line in errors)
        assert len(contracts) == 1
        assert len(totals) == 1
        assert helps == []

    @pytest.mark.parametrize(
        "edit",
        [
            lambda value: value.replace("texto base", "texto cambiado"),
            lambda value: value.replace(
                "- closed: 2026-01-01", "# Nota\n- closed: 2026-01-01"
            ),
            lambda value: value + "---\ntexto detras\n",
        ],
        ids=["word", "middle-heading", "tail-text"],
    )
    def test_081f_edited_listed_block_breaks_digest(
        self, tmp_path: Path, capsys, edit
    ) -> None:
        """Reject a listed block after a substantive or in-block edit."""
        tickets = self._write(tmp_path, self._terminal())
        self._inherit(tickets, capsys)
        tickets.write_bytes(edit(self._terminal()).encode("utf-8"))
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert sum(line.startswith("ERROR ") for line in output.splitlines()) == 10
        assert sum(line.startswith("AVISO") for line in output.splitlines()) == 0

    def test_081f_live_empty_list_does_not_inherit_after_closure(
        self, tmp_path: Path, capsys
    ) -> None:
        """An empty list made for a live ticket never exempts its later closure."""
        tickets = self._write(tmp_path, self._terminal(status="review"))
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert len(self._output_parts(output)[0]) == 10
        rc, _ = self._inherit(tickets, capsys)
        assert rc == 0
        assert (
            json.loads(self._list(tickets).read_text(encoding="utf-8"))["heredados"]
            == []
        )
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert len(self._output_parts(output)[0]) == 10
        tickets.write_bytes(self._terminal().encode("utf-8"))
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        errors, contracts, totals, helps = self._output_parts(output)
        assert len(errors) == 10
        assert contracts == []
        assert totals == []
        assert helps == []

    def test_081f_inherited_missing_closure_trace_remains_error(
        self, tmp_path: Path, capsys
    ) -> None:
        """Inherit fields but keep closure_trace mandatory."""
        tickets = self._write(tmp_path, self._terminal(trace=False))
        self._inherit(tickets, capsys)
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 1
        assert len(errors) == 1
        assert "field=closure_trace" in output
        assert len(contracts) == 1
        assert len(totals) == 1
        assert helps == []
        assert all(field in output for field in TERMINAL_FIELDS_081F)

    @pytest.mark.parametrize("broken", [False, True], ids=["healthy", "broken"])
    def test_081f_second_creation_is_exclusive_for_healthy_or_broken_list(
        self, tmp_path: Path, capsys, broken: bool
    ) -> None:
        """Never extend an existing list, whether valid or malformed."""
        tickets = self._write(tmp_path, self._terminal())
        self._inherit(tickets, capsys)
        inheritance = self._list(tickets)
        before = inheritance.read_bytes()
        tickets.write_bytes(
            (
                self._terminal() + self._terminal("T-081F-005", include_title=False)
            ).encode("utf-8")
        )
        if broken:
            inheritance.write_bytes(b"{")
            before = b"{"
        rc, output = self._inherit(tickets, capsys)
        assert rc != 0
        assert inheritance.read_bytes() == before
        assert "ya existe" in output

    def test_081f_empty_list_blocks_help_and_second_creation(
        self, tmp_path: Path, capsys
    ) -> None:
        """An existing empty list suppresses help and remains exclusive."""
        tickets = self._write(tmp_path, self._terminal(status="review"))
        self._inherit(tickets, capsys)
        assert (
            json.loads(self._list(tickets).read_text(encoding="utf-8"))["heredados"]
            == []
        )
        before = self._list(tickets).read_bytes()
        tickets.write_bytes(self._terminal().encode("utf-8"))
        rc, _ = self._inherit(tickets, capsys)
        assert rc != 0
        assert self._list(tickets).read_bytes() == before
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert sum(line.startswith("ERROR ") for line in output.splitlines()) == 10
        assert sum(line.startswith("AYUDA:") for line in output.splitlines()) == 0

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda data: b"\xff",
            lambda data: b"{",
            lambda data: {**data, "version": 2},
            lambda data: {**data, "version": True},
            lambda data: {
                key: value for key, value in data.items() if key != "version"
            },
            lambda data: [],
            lambda data: {**data, "heredados": {}},
            lambda data: {**data, "extra": 1},
            lambda data: {
                **data,
                "heredados": data["heredados"] + [{"id": "T-X", "sha256": "0" * 63}],
            },
            lambda data: {
                **data,
                "heredados": data["heredados"] + [{"id": "T-X", "sha256": "z" * 64}],
            },
            lambda data: {
                **data,
                "heredados": data["heredados"]
                + [{"id": "T-X", "sha256": "0" * 64 + "\n"}],
            },
        ],
        ids=[
            "utf8",
            "cut",
            "version-2",
            "version-bool",
            "version-missing",
            "root-list",
            "entries-object",
            "extra-key",
            "short-hex",
            "non-hex",
            "newline-hex",
        ],
    )
    def test_081f_malformed_inheritance_list_is_single_list_error(
        self, tmp_path: Path, capsys, mutate
    ) -> None:
        """Reject every malformed list without emitting contract notices or help."""
        tickets = self._write(tmp_path, self._terminal())
        self._inherit(tickets, capsys)
        inheritance = self._list(tickets)
        data = json.loads(inheritance.read_text(encoding="utf-8"))
        changed = mutate(data)
        inheritance.write_bytes(
            changed
            if isinstance(changed, bytes)
            else json.dumps(changed).encode("utf-8")
        )
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 1
        assert len(errors) == 11
        json_errors = [line for line in errors if str(inheritance) in line]
        assert len(json_errors) == 1
        assert f"| file={tickets} |" in json_errors[0]
        assert contracts == []
        assert totals == []
        assert helps == []
        tickets.write_bytes(self._terminal(complete=True).encode("utf-8"))
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert sum(line.startswith("ERROR ") for line in output.splitlines()) == 1

    def test_081f_creation_and_validation_normalize_crlf_and_trailing_spaces(
        self, tmp_path: Path, capsys
    ) -> None:
        """Treat CRLF and trailing spaces as equivalent digest representations."""
        content = self._terminal()
        tickets = self._write(tmp_path, content)
        self._inherit(tickets, capsys)
        tickets.write_bytes(content.replace("\n", "\r\n").encode("utf-8"))
        rc, _ = self._validate(tickets, capsys)
        assert rc == 0
        spaced = "\n".join(f"{line}   " for line in content.split("\n"))
        tickets.write_bytes(spaced.encode("utf-8"))
        rc, _ = self._validate(tickets, capsys)
        assert rc == 0

    def test_081f_tail_separator_and_heading_do_not_change_digest(
        self, tmp_path: Path, capsys
    ) -> None:
        """Ignore only terminal separator, blank, and heading lines at block tail."""
        old = self._terminal()
        tickets = self._write(tmp_path, old)
        self._inherit(tickets, capsys)
        new = self._terminal("T-081F-006", include_title=False, complete=True)
        tickets.write_bytes((old + "---\n\n# Otra seccion\n" + new).encode("utf-8"))
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 0
        assert errors == []
        assert len(contracts) == 1
        assert len(totals) == 1
        assert helps == []

    def test_081f_duplicate_id_listed_before_unlisted_variant(
        self, tmp_path: Path, capsys
    ) -> None:
        """Consume only the matching duplicate and report the changed duplicate's nine fields."""
        old = self._terminal()
        tickets = self._write(tmp_path, old)
        self._inherit(tickets, capsys)
        changed = self._terminal(prose="texto diferente")
        changed = changed.replace(
            "- closed: 2026-01-01\n",
            "- closed: 2026-01-01\n- **Objective-Link:** foo\n",
        )
        tickets.write_bytes(
            (changed + self._terminal(include_title=False)).encode("utf-8")
        )
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 1
        assert len(errors) == 9
        assert all("Objective-Link" not in line for line in errors)
        assert len(contracts) == 1
        assert all(field in contracts[0] for field in TERMINAL_FIELDS_081F)
        assert len(totals) == 1
        assert helps == []

    def test_081f_duplicate_literal_after_list_is_one_inherited_one_new(
        self, tmp_path: Path, capsys
    ) -> None:
        """A copied block after list creation gets one notice and ten errors."""
        old = self._terminal(include_title=False)
        tickets = self._write(tmp_path, old)
        self._inherit(tickets, capsys)
        tickets.write_bytes((old + old).encode("utf-8"))
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 1
        assert len(errors) == 10
        assert len(contracts) == 1
        assert len(totals) == 1
        assert helps == []

    def test_081f_duplicate_literals_present_at_creation_both_inherit(
        self, tmp_path: Path, capsys
    ) -> None:
        """Create two counter entries for two identical blocks and consume both."""
        old = self._terminal(include_title=False)
        tickets = self._write(tmp_path, old + old)
        rc, _ = self._inherit(tickets, capsys)
        assert rc == 0
        data = json.loads(self._list(tickets).read_text(encoding="utf-8"))
        assert len(data["heredados"]) == 2
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 0
        assert errors == []
        assert len(contracts) == 2
        assert len(totals) == 1
        assert helps == []

    def test_081f_help_is_once_without_list_and_absent_with_list_or_live_only(
        self, tmp_path: Path, capsys
    ) -> None:
        """Emit one help line per file only for terminal debt without a list."""
        tickets = self._write(
            tmp_path,
            self._terminal("T-081F-001")
            + self._terminal("T-081F-002", include_title=False),
        )
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert sum(line.startswith("AYUDA:") for line in output.splitlines()) == 1
        assert "--heredar-terminales" in output and str(tickets) in output
        self._inherit(tickets, capsys)
        rc, output = self._validate(tickets, capsys)
        assert sum(line.startswith("AYUDA:") for line in output.splitlines()) == 0
        live = self._write(tmp_path, self._terminal(status="review"), "live.md")
        rc, output = self._validate(live, capsys)
        assert rc == 1
        assert sum(line.startswith("AYUDA:") for line in output.splitlines()) == 0

    def test_081f_same_list_does_not_apply_to_different_file(
        self, tmp_path: Path, capsys
    ) -> None:
        """Scope inheritance to the exact source filename."""
        source = self._write(tmp_path, self._terminal())
        self._inherit(source, capsys)
        other = self._write(tmp_path, self._terminal(), "other.md")
        rc, output = self._validate(other, capsys)
        assert rc == 1
        assert sum(line.startswith("ERROR ") for line in output.splitlines()) == 10
        assert sum(line.startswith("AVISO") for line in output.splitlines()) == 0

    def test_081f_status_on_the_next_line_is_read_as_before(
        self, tmp_path: Path, capsys
    ) -> None:
        """Read a terminal status value placed on the following line."""
        block = (
            "## T-081F-NEXT\n\n"
            "- **status:**\n"
            "completed\n"
            "- closed: 2026-01-01\n"
            "texto base\n"
        )
        tickets = self._write(tmp_path, block)
        rc, output = self._validate(tickets, capsys)
        assert rc == 1
        assert len(self._output_parts(output)[0]) == 10
        rc, output = self._inherit(tickets, capsys)
        assert rc == 0
        assert (
            len(
                json.loads(self._list(tickets).read_text(encoding="utf-8"))["heredados"]
            )
            == 1
        )
        rc, output = self._validate(tickets, capsys)
        assert rc == 0
        assert len(self._output_parts(output)[1]) == 1

    def test_081f_complete_block_does_not_spend_its_entry(
        self, tmp_path: Path, capsys
    ) -> None:
        """Do not consume or report an inheritance entry for a complete terminal."""
        block = self._terminal("T-081F-COMPLETE", include_title=False, complete=True)
        tickets = self._write(tmp_path, block)
        inheritance = self._list(tickets)
        inheritance.write_bytes(
            json.dumps(
                {
                    "version": 1,
                    "heredados": [
                        {
                            "id": "T-081F-COMPLETE",
                            "sha256": _validator._block_digest(block),
                        }
                    ],
                }
            ).encode("utf-8")
        )
        rc, output = self._validate(tickets, capsys)
        errors, contracts, totals, helps = self._output_parts(output)
        assert rc == 0
        assert errors == []
        assert contracts == []
        assert totals == []
        assert helps == []

    @pytest.mark.parametrize(
        "argv",
        [
            lambda tickets: ["--heredar-terminales", str(tickets), "--tickets", "otro"],
            lambda tickets: ["--heredar-terminales", str(tickets), "--tickets", ""],
            lambda tickets: ["--heredar-terminales", str(tickets), "--plan", "otro"],
            lambda tickets: ["--heredar-terminales", str(tickets), str(tickets)],
            lambda tickets: [
                "--heredar-terminales",
                str(tickets),
                "--heredar-terminales",
                str(tickets),
            ],
        ],
        ids=["typed", "empty-typed", "plan", "positional", "repeated"],
    )
    def test_081f_inherit_command_must_be_solo(
        self, tmp_path: Path, capsys, argv
    ) -> None:
        """Reject positional, typed, empty typed, and repeated command combinations."""
        tickets = self._write(tmp_path, self._terminal())
        rc = main(argv(tickets))
        capsys.readouterr()
        assert rc != 0
        assert list(tmp_path.glob("*.heredados.json")) == []

    @pytest.mark.parametrize(
        "kind", ["missing", "empty", "utf8"], ids=["missing", "empty", "utf8"]
    )
    def test_081f_inherit_command_requires_readable_contract_material(
        self, tmp_path: Path, capsys, kind: str
    ) -> None:
        """Reject absent, blockless, and non-UTF-8 source material without writing JSON."""
        tickets = tmp_path / f"{kind}.md"
        if kind == "empty":
            tickets.write_bytes(b"sin bloques")
        elif kind == "utf8":
            tickets.write_bytes(b"\xff")
        rc = main(["--heredar-terminales", str(tickets)])
        capsys.readouterr()
        assert rc != 0
        assert list(tmp_path.glob("*.heredados.json")) == []


def _contrato_corto_081g(
    *, status: str = "completed", traza: str = "Evidence: commit:abc1234"
) -> str:
    """Before: recibe estado y traza. During: monta un contrato corto. After: devuelve texto LF."""
    return (
        "# Ticket Contracts\n\n"
        "## T-081G-001\n\n"
        f"**status:** {status}\n"
        f"{traza}\n"
        "**ticket_id:** WOT-2026-999x\n"
        "- **Premise:** p\n"
        "- **DoD:** d\n"
        "- **Depende de:** -\n"
    )


_LONG_FIELDS_081G = [
    "Objective-Link",
    "Plan-Link",
    "Premise Re-check",
    "Context Baseline",
    "Forbidden Surfaces",
    "STOP conditions",
    "CONTRACT_GAP",
    "Builder clarification",
]


@pytest.mark.parametrize(
    "caso, contenido, esperado",
    [
        pytest.param("c01_evidence", _contrato_corto_081g(), [], id="c01_evidence"),
        pytest.param(
            "c01_closed",
            _contrato_corto_081g(traza="closed: 2026-12-27"),
            [],
            id="c01_closed",
        ),
        pytest.param(
            "c02_sin_traza",
            _contrato_corto_081g(traza=""),
            ["closure_trace"],
            id="c02_sin_traza",
        ),
        pytest.param(
            "c03_ticket_id",
            _contrato_corto_081g().replace("**ticket_id:** WOT-2026-999x\n", ""),
            _LONG_FIELDS_081G,
            id="c03_ticket_id",
        ),
        pytest.param(
            "c03_premise",
            _contrato_corto_081g().replace("- **Premise:** p\n", ""),
            [*_LONG_FIELDS_081G[:2], "Premise", *_LONG_FIELDS_081G[2:]],
            id="c03_premise",
        ),
        pytest.param(
            "c03_dod",
            _contrato_corto_081g().replace("- **DoD:** d\n", ""),
            [*_LONG_FIELDS_081G[:5], "DoD", *_LONG_FIELDS_081G[5:]],
            id="c03_dod",
        ),
        pytest.param(
            "c03_depende",
            _contrato_corto_081g().replace("- **Depende de:** -\n", ""),
            _LONG_FIELDS_081G,
            id="c03_depende",
        ),
        pytest.param(
            "c04_vacio",
            _contrato_corto_081g()
            .replace("**ticket_id:** WOT-2026-999x\n", "")
            .replace("- **Premise:** p\n", "")
            .replace("- **DoD:** d\n", "")
            .replace("- **Depende de:** -\n", ""),
            [
                "Objective-Link",
                "Plan-Link",
                "Premise",
                "Premise Re-check",
                "Context Baseline",
                "Forbidden Surfaces",
                "DoD",
                "STOP conditions",
                "CONTRACT_GAP",
                "Builder clarification",
            ],
            id="c04_vacio",
        ),
        pytest.param(
            "c05_congelado",
            _contrato_corto_081g(status="frozen", traza=""),
            [*_LONG_FIELDS_081G, "memory_matrix"],
            id="c05_congelado",
        ),
        pytest.param(
            "c06_na_vacio",
            _contrato_corto_081g().replace("- **Premise:** p", "- **Premise:** N/A ()"),
            ["Premise"],
            id="c06_na_vacio",
        ),
        pytest.param(
            "c07_crecido",
            _contrato_corto_081g()
            + "\n".join(
                f"- **{field}:** x"
                for field in [
                    "Objective-Link",
                    "Plan-Link",
                    "Premise Re-check",
                    "Context Baseline",
                    "Forbidden Surfaces",
                    "STOP conditions",
                    "Builder clarification",
                ]
            )
            + "\n",
            ["CONTRACT_GAP"],
            id="c07_crecido",
        ),
        pytest.param(
            "c07_stop_na",
            _contrato_corto_081g() + "- **STOP conditions:** N/A ()\n",
            _LONG_FIELDS_081G,
            id="c07_stop_na",
        ),
        pytest.param(
            "c07_prosa",
            _contrato_corto_081g().replace(
                "- **Premise:** p",
                "- **Premise:** el Plan-Link y la CONTRACT_GAP no hacen falta",
            ),
            [],
            id="c07_prosa",
        ),
        pytest.param(
            "c07_plantilla",
            _contrato_corto_081g()
            + "- **Premise Re-check (read-only):** x\n"
            + "- **Context Baseline Evidence:** x\n"
            + "- **CONTRACT_GAP behavior:** x\n"
            + "- **Builder clarification budget:** x\n",
            ["Objective-Link", "Plan-Link", "Forbidden Surfaces", "STOP conditions"],
            id="c07_plantilla",
        ),
        pytest.param(
            "c07_parecida",
            _contrato_corto_081g()
            + "  Plan-Link y CONTRACT_GAP no hacen falta\n"
            + "  Plan-Linkado: otra palabra\n"
            + "  **CONTRACT_GAPS:** otra palabra\n",
            [],
            id="c07_parecida",
        ),
    ],
)
def test_081g_contrato_corto(
    tmp_path: Path, caso: str, contenido: str, esperado: list[str]
) -> None:
    """Before: recibe un caso corto. During: valida el contrato temporal. After: compara campos ordenados."""
    contrato = tmp_path / "ticket_contracts.md"
    contrato.write_text(contenido, encoding="utf-8", newline="\n")
    resultado = VResult()
    validate_ticket_contracts(str(contrato), resultado)
    campos = [error.field_ for error in resultado.errors]
    assert campos == esperado, f"{caso}: {campos}"
