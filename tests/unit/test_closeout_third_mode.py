"""Contract tests for the deferred FINAL closeout mode (WOT-2026-061d).

Before: the canonical closeout prompt exists in ``prompts/``.
During: read the prompt and isolate each contractual clause by stable headings.
After: each DoD clause fails independently when its own wording is removed.
"""

from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parents[2]
PROMPT = MOTOR_ROOT / "prompts" / "orchestrator_session_close_full_audit.md"


def _read_prompt() -> str:
    """Read the canonical prompt used by the contract tests."""
    assert PROMPT.is_file(), f"prompt canonico ausente: {PROMPT}"
    return PROMPT.read_text(encoding="utf-8")


def _modes_section(text: str) -> str:
    """Isolate the mode declarations from the sibling-skill guidance."""
    start = text.find("### Tres modos:")
    end = text.find("Distincion con skills hermanas:", start)
    assert start != -1 and end != -1, "no se pudo aislar la seccion de modos"
    return text[start:end]


def _stop_rule(text: str) -> str:
    """Isolate the stop rule from the executable prompt body."""
    start = text.find("REGLA DE PARADA")
    end = text.find("Ejecuta en este orden", start)
    assert start != -1 and end != -1, "no se pudo aislar la regla de parada"
    return text[start:end]


def test_prompt_declares_deferred_final_mode_with_safe_closeout() -> None:
    """The third mode requires traceability and a finite, non-green close."""
    section = _modes_section(_read_prompt())

    assert "cierre FINAL-diferido por causa ajena" in section
    assert "cita por comando" in section and "ficha viva" in section
    assert "parte de parada" in section
    assert "falso verde" in section
    assert "sesion abierta indefinidamente" in section


def test_prompt_stop_rule_distinguishes_owned_and_external_red_gates() -> None:
    """An owned red gate stops, while a pre-filed external one may defer."""
    rule = _stop_rule(_read_prompt())

    assert "rojo-propio" in rule
    assert "DETENTE" in rule and "volver al Builder" in rule
    assert "rojo-ajeno" in rule
    assert "tercer modo" in rule and "cita" in rule


def test_prompt_documents_skip_gates_boundary_and_real_code_citations() -> None:
    """The prompt records what ``--skip-gates`` does and does not waive."""
    text = _read_prompt()

    assert "--skip-gates" in text
    assert "rc=0" in text and "prepush_check" in text
    assert "NO cubre" in text and "session_closeout" in text
    assert "NO sustituye" in text and "ficha ajena" in text
    assert ".agent/agent_controller.py:7364" in text
    assert "scripts/session_closeout.py:3309" in text
    assert "scripts/prepush_check.py:5469" in text
