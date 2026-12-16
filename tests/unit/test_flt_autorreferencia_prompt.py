"""Contract tests for the bootstrap prompt FLT self-reference instruction."""

from __future__ import annotations

import re
import sys
from pathlib import Path


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_AGENT_DIR = _PROJECT_ROOT / ".agent"
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))

from scope_gate import (  # noqa: E402
    EXCLUDE_FILES_REL,
    parse_flt_raw_buckets,
    parse_flt_raw_paths,
)


_TICKET_CONTRACT_PATH = ".agent/planning/ticket_contracts.md"


def _find_flt_autorreferencia_instruction(prompt_text: str) -> dict[str, object]:
    """Before: identify the Paso 1 section and its FLT self-reference clause.

    During: inspect the real section boundaries, obligation marker, FLT wording,
    route bullet, conditional closeout artifact, and blocking consequence.

    After: return validity, source line, section membership, and a reason.
    """
    lines = prompt_text.splitlines()
    section_start = next(
        (index for index, line in enumerate(lines) if line.startswith("## Paso 1 ")),
        None,
    )
    if section_start is None:
        return {
            "present": False,
            "line_number": None,
            "within_step_one": False,
            "reason": "Paso 1 section is missing",
        }

    section_end = next(
        (
            index
            for index in range(section_start + 1, len(lines))
            if lines[index].startswith("## ")
        ),
        len(lines),
    )
    # Use route plus work_plan because M3 removes "Obligatorio:" and must not collapse with M1.
    candidate_indexes = [
        index
        for index, line in enumerate(lines)
        if _TICKET_CONTRACT_PATH in line and "work_plan" in line
    ]
    if not candidate_indexes:
        return {
            "present": False,
            "line_number": None,
            "within_step_one": False,
            "reason": "missing route bullet",
        }

    candidate_index = candidate_indexes[0]
    candidate_line = lines[candidate_index]
    within_step_one = section_start <= candidate_index < section_end
    if not within_step_one:
        return {
            "present": False,
            "line_number": candidate_index + 1,
            "within_step_one": False,
            "reason": "instruction is outside Paso 1",
        }
    if not re.search(r"\bObligatorio:\s*", candidate_line):
        return {
            "present": False,
            "line_number": candidate_index + 1,
            "within_step_one": True,
            "reason": "instruction lacks mandatory marker",
        }
    required_fragments = (
        "Files Likely Touched",
        "CIERRE_PARCIAL_<ticket>.md",
        "checkpoint has files outside Files Likely Touched: "
        ".agent/planning/ticket_contracts.md",
    )
    if not all(fragment in candidate_line for fragment in required_fragments):
        return {
            "present": False,
            "line_number": candidate_index + 1,
            "within_step_one": True,
            "reason": "instruction is incomplete",
        }
    return {
        "present": True,
        "line_number": candidate_index + 1,
        "within_step_one": True,
        "reason": "valid",
    }


def _write_synthetic_work_plan(tmp_path: Path, route_line: str) -> str:
    """Before: prepare a minimal mixed ticket work plan in a temporary path.

    During: write a flat Files Likely Touched section with the supplied route.

    After: return the exact work plan text consumed by the real scope parser.
    """
    content = (
        "# Synthetic work plan\n"
        "deliverable_type: mixed\n"
        "delivery_authority: repo_motor\n"
        "\n"
        "## Files Likely Touched\n"
        f"{route_line}\n"
        "- `prompts/example.md`\n"
    )
    work_plan_path = tmp_path / "work_plan.md"
    work_plan_path.write_text(content, encoding="utf-8")
    return work_plan_path.read_text(encoding="utf-8")


def _outside_flt(motor_set: set[str], work_plan_content: str) -> set[str]:
    """Before: receive the checkpoint set and the work plan text.

    During: obtain the motor FLT through scope_gate's production parser.

    After: return checkpoint paths absent from the parsed FLT.
    """
    flt_set = parse_flt_raw_paths(
        work_plan_content,
        delivery_authority="repo_motor",
        target="motor",
        deliverable_type="mixed",
    )
    return motor_set - flt_set


def test_prompt_requires_flt_autorreferencia_in_step_one() -> None:
    """Before: load the productive bootstrap prompt from the motor root.

    During: exercise the pure detector against the real text and in-memory
    M1, M2, and M3 mutations plus the existing route mention control.

    After: accept only the mandatory, in-section FLT instruction.
    """
    prompt_path = (
        _PROJECT_ROOT / "prompts" / "orchestrator_prepare_and_launch_ticket.md"
    )
    prompt_text = prompt_path.read_text(encoding="utf-8")
    result = _find_flt_autorreferencia_instruction(prompt_text)

    assert result["present"] is True, "real prompt lacks the required FLT instruction"
    assert result["within_step_one"] is True, "instruction is outside Paso 1"
    line_number = result["line_number"]
    assert isinstance(line_number, int), "detector did not report an instruction line"
    instruction_line = prompt_text.splitlines()[line_number - 1]

    without_instruction = prompt_text.replace(instruction_line, "", 1)
    missing_result = _find_flt_autorreferencia_instruction(without_instruction)
    assert _TICKET_CONTRACT_PATH in without_instruction, (
        "the existing route mention must remain in the M1 mutant"
    )
    assert missing_result["present"] is False, "M1 deletion was not detected"
    assert missing_result["reason"] == "missing route bullet", (
        "M1 must fail because the instruction is absent, not because of position"
    )

    moved_instruction = "\n".join(
        [line for line in prompt_text.splitlines() if line != instruction_line]
        + [instruction_line]
    )
    moved_result = _find_flt_autorreferencia_instruction(moved_instruction)
    assert moved_result["present"] is False, (
        "M2 instruction outside Paso 1 was accepted"
    )
    assert moved_result["within_step_one"] is False, "M2 position failure was missed"
    assert moved_result["reason"] == "instruction is outside Paso 1", (
        "M2 must report a position failure"
    )

    non_mandatory = prompt_text.replace("Obligatorio:", "Se recomienda:", 1)
    non_mandatory_result = _find_flt_autorreferencia_instruction(non_mandatory)
    assert non_mandatory_result["present"] is False, (
        "M3 non-mandatory wording was accepted"
    )
    assert non_mandatory_result["reason"] == "instruction lacks mandatory marker", (
        "M3 must report missing obligation"
    )


def test_scope_gate_parser_keeps_ticket_contract_route_strict(tmp_path: Path) -> None:
    """Before: create compliant, omitted, and malformed FLT work plans.

    During: use parse_flt_raw_paths and parse_flt_raw_buckets from scope_gate
    and compare each result with the literal checkpoint motor set.

    After: prove inclusion clears only the declared route and omission or bad
    token position keeps the real checkpoint path outside the FLT.
    """
    ticket_path = _TICKET_CONTRACT_PATH
    other_ticket_path = ".agent/planning/other-ticket.md"
    motor_set = {ticket_path, "prompts/example.md"}

    included_plan = _write_synthetic_work_plan(tmp_path, f"- `{ticket_path}`")
    included_buckets = parse_flt_raw_buckets(
        included_plan,
        delivery_authority="repo_motor",
        deliverable_type="mixed",
    )
    included_flt = parse_flt_raw_paths(
        included_plan,
        delivery_authority="repo_motor",
        target="motor",
        deliverable_type="mixed",
    )
    assert ticket_path in included_buckets["motor"], (
        "real parser did not route the compliant path to motor"
    )
    assert ticket_path in included_flt, "compliant FLT omitted the ticket route"
    assert _outside_flt(motor_set, included_plan) == set(), (
        "compliant FLT must leave no checkpoint path outside the FLT"
    )
    strict_motor_set = motor_set | {other_ticket_path}
    assert _outside_flt(strict_motor_set, included_plan) == {other_ticket_path}, (
        "strict scope must keep an unrelated ticket path visible"
    )

    omitted_plan = _write_synthetic_work_plan(tmp_path, "- `prompts/example.md`")
    assert _outside_flt({ticket_path}, omitted_plan) == {ticket_path}, (
        "M4 omission must keep exactly ticket_contracts.md outside the FLT"
    )

    malformed_plan = _write_synthetic_work_plan(tmp_path, f"- Archivo: {ticket_path}")
    malformed_flt = parse_flt_raw_paths(
        malformed_plan,
        delivery_authority="repo_motor",
        target="motor",
        deliverable_type="mixed",
    )
    assert ticket_path not in malformed_flt, "M6 bad first token was parsed as a route"
    assert ticket_path in _outside_flt({ticket_path}, malformed_plan), (
        "M6 must preserve the real scope blocking effect"
    )
    ticket_basename = Path(ticket_path).name
    assert ticket_basename not in EXCLUDE_FILES_REL, (
        "scope exclusions must not relax ticket_contracts.md scrutiny"
    )


def test_prompt_flt_example_round_trips_through_scope_gate(tmp_path: Path) -> None:
    """Before: read the productive prompt and locate its FLT example route.

    During: parse a work plan built from the extracted route and mutate that
    route in memory with a backslash to model the rejected legacy example.

    After: require the clean example to round-trip exactly and the mutation to
    miss the exact productive route.
    """
    prompt_path = (
        _PROJECT_ROOT / "prompts" / "orchestrator_prepare_and_launch_ticket.md"
    )
    prompt_text = prompt_path.read_text(encoding="utf-8")
    match = re.search(r"ruta entre backticks:\s*`([^`]+)`", prompt_text)
    assert match is not None, "prompt lacks the stable FLT example anchor"
    extracted = match.group(1)
    assert extracted == _TICKET_CONTRACT_PATH, (
        "prompt FLT example does not name the productive route exactly"
    )

    clean_plan = _write_synthetic_work_plan(tmp_path, f"- `{extracted}`")
    clean_flt = parse_flt_raw_paths(
        clean_plan,
        delivery_authority="repo_motor",
        target="motor",
        deliverable_type="mixed",
    )
    assert _TICKET_CONTRACT_PATH in clean_flt, (
        "clean prompt example did not round-trip through the real parser"
    )
    assert "/.agent/planning/ticket_contracts.md/" not in clean_flt, (
        "clean prompt example produced slash-wrapped route"
    )

    legacy_fragment = extracted.replace(".", "\\.", 1)
    legacy_plan = _write_synthetic_work_plan(tmp_path, f"- `{legacy_fragment}`")
    legacy_flt = parse_flt_raw_paths(
        legacy_plan,
        delivery_authority="repo_motor",
        target="motor",
        deliverable_type="mixed",
    )
    assert _TICKET_CONTRACT_PATH not in legacy_flt, (
        "legacy escaped example unexpectedly produced the exact productive route"
    )
