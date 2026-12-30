"""Probe de la politica de publicacion por vuelo (2026-10-19): el push se hace
UNA sola vez al final de TODOS los tickets, nunca por ticket.

Contrato verificado aqui (barrera de FORMA, no de VERDAD: no detecta si un
vuelo real obedece la norma, solo evita que la clausula se pierda sin querer):

  (a) ``AGENTS.md`` fija la regla transversal (push de vuelo, no de ticket) y
      el estado declarado cuando no hay autorizacion registrada.
  (b) ``prompts/orchestrator_autonomous_ticket_batch.md`` la declara para el
      ejecutor que corre muchos tickets (el caso donde la autonomia se rompe).
  (c) ``prompts/orchestrator_pipeline_codeonly.md`` dice "final de TODOS los
      tickets del vuelo", no solo "final de sesion".
  (d) ``prompts/orchestrator_session_bootstrap.md`` mantiene el UN solo push
      al final de la cola/vuelo.
  (e) ``prompts/orchestrator_session_bootstrap_design.md`` exige que el plan
      de vuelo declare la decision de publicacion POR ADELANTADO.
  (f) ``flight_push_policy.md`` fija la subseccion "Memoria del cierre de
      pipeline" y ``memory_upload.md`` la referencia sin renumerar (WOT-2026-239q).

Rigor proporcional (documentation): la barrera es textual; no hay logica de
produccion que ejecutar.
"""

from __future__ import annotations

import re
from pathlib import Path


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
_AGENTS = _MOTOR_ROOT / "AGENTS.md"
_FLIGHT_PUSH_POLICY = (
    _MOTOR_ROOT / ".agent" / "rules" / "common" / "flight_push_policy.md"
)
_MEMORY_UPLOAD = _MOTOR_ROOT / "prompts" / "memory_upload.md"
_BATCH = _MOTOR_ROOT / "prompts" / "orchestrator_autonomous_ticket_batch.md"
_CODEONLY = _MOTOR_ROOT / "prompts" / "orchestrator_pipeline_codeonly.md"
_BOOTSTRAP = _MOTOR_ROOT / "prompts" / "orchestrator_session_bootstrap.md"
_DESIGN = _MOTOR_ROOT / "prompts" / "orchestrator_session_bootstrap_design.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _normal(text: str) -> str:
    return " ".join(text.split())


def test_agents_md_declares_flight_level_push() -> None:
    """WOT-2026-114d comprimio esta seccion (X-09): AGENTS.md conserva la
    regla transversal corta y apunta al detalle en flight_push_policy.md;
    no re-declara el texto largo original."""
    text = _read(_AGENTS)
    assert "Push por vuelo: UN solo push al final de TODOS los tickets" in text
    assert "La publicacion es una accion del VUELO, no del ticket:" in text
    assert "NO se pushea entre tickets" in text
    assert "PUBLICACION_PENDIENTE_AUTORIZACION" in text
    assert ".agent/rules/common/flight_push_policy.md" in text


def test_agents_md_declares_process_decision_search() -> None:
    """El guard ``check_process_decision_search`` exige BUSQUEDA-PREVIA cuando
    el artefacto se autodeclara DECISION DE PROCESO (WOT-2026-104b). Tras la
    compresion WOT-2026-114d (X-09: AGENTS.md apunta, el fichero referenciado
    gobierna), esta auto-declaracion concreta vive en flight_push_policy.md,
    no inline en AGENTS.md -- se verifica ahi."""
    text = _read(_FLIGHT_PUSH_POLICY)
    assert "DECISION DE PROCESO: la publicacion se difiere al final del vuelo" in text
    assert "BUSQUEDA-PREVIA: PROTOCOLO ENCONTRADO:" in text


def test_batch_executor_declares_flight_level_publication() -> None:
    text = _read(_BATCH)
    assert "Publication is FLIGHT-LEVEL: ONE push at the END of ALL tickets" in text
    assert "never pushes between" in text or "never pushes between tickets" in text
    assert "PUBLICACION_PENDIENTE_AUTORIZACION" in text
    assert "nunca por ticket" in text  # PROMPT-SUMMARY (what:)


def test_codeonly_prompt_says_all_tickets_not_session() -> None:
    text = _read(_CODEONLY)
    assert "al final de TODOS los tickets del vuelo" in text
    assert "PUBLICACION_PENDIENTE_AUTORIZACION" in text


def test_bootstrap_keeps_one_push_at_the_end_of_the_queue() -> None:
    text = _read(_BOOTSTRAP)
    assert "UN solo push al" in text
    assert "final de TODOS los tickets de la cola/vuelo" in text


def test_design_prompt_requires_publication_decision_up_front() -> None:
    text = _read(_DESIGN)
    assert "PUBLICACION: autorizada | pendiente" in text
    assert "UNA sola vez al final de TODOS" in text


def test_flight_push_policy_declares_pipeline_close_memory_contract() -> None:
    text = _read(_FLIGHT_PUSH_POLICY)
    start_marker = "#### Memoria del cierre de pipeline"
    end_marker = "#### Extension: push a una rama con trafico concurrente"
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    subsection = text[start:end]
    assert subsection.strip()
    assert "la APRUEBA el usuario" in subsection
    assert "MISMO momento en que se le presenta el push" in subsection
    assert "primero se hace el" in subsection
    push_index = subsection.index("push y despues")
    next_pipeline_index = subsection.index("INICIO del pipeline siguiente")
    assert push_index < next_pipeline_index
    assert "90b32f19-5a31-4673-99ec-a983d9d2905d" in subsection
    assert "MESSAGEID_USUARIO_PENDIENTE" not in subsection


def test_memory_upload_points_to_flight_push_policy_memory_contract() -> None:
    text = _read(_MEMORY_UPLOAD)
    assert ".agent/rules/common/flight_push_policy.md" in text
    assert "90b32f19-5a31-4673-99ec-a983d9d2905d" in text


_PP_SECTION_START = "#### Procedimiento minimo de cierre manual y recibo PP"
_PP_SECTION_END = "#### Extension: push a una rama con trafico concurrente"


def _pp_section() -> str:
    text = _read(_FLIGHT_PUSH_POLICY)
    start = text.index(_PP_SECTION_START)
    end = text.index(_PP_SECTION_END, start)
    return text[start:end]


def _pp_section_normal() -> str:
    return _normal(_pp_section())


def test_a01_pp_section_is_unique_with_seven_ordered_steps() -> None:
    text = _read(_FLIGHT_PUSH_POLICY)
    assert text.count(_PP_SECTION_START) == 1
    section = _pp_section()
    steps = re.findall(r"(?m)^(\d)\.\s", section)
    assert steps == [str(n) for n in range(1, 8)]


def test_a02_pp_section_keeps_order_and_names_k_l2_without_green() -> None:
    section = _pp_section_normal()
    idx_k = section.index("Si K o L2 no son verificables")
    idx_l1 = section.index("L1, PS, S y PP")
    assert idx_k < idx_l1
    assert "nunca se presenta como cierre automatico GREEN" in section


def test_a03_pp_section_receipt_root_and_handwritten_mark() -> None:
    section = _pp_section_normal()
    assert ".agent/runtime/pipeline_close/receipt_{derived_repo}_{sha}.json" in section
    assert "escrito a mano" in section


def test_a04_pp_section_requires_messageid_and_phrase_per_head() -> None:
    section = _pp_section_normal()
    assert "messageId" in section
    assert "frase nueva" in section
    assert "no se reutiliza" in section


def test_a05_pp_section_declares_withdrawal_condition() -> None:
    section = _pp_section_normal()
    assert "WOT-2026-398b" in section
    assert "WOT-2026-398c" in section
    assert "integradas y verdes" in section
    assert "no se decide por un messageId aislado" in section


def test_a06_pp_section_has_no_placeholders_and_no_affirmative_green() -> None:
    section = _pp_section_normal()
    for marker in ("<", ">", "TODO", "POR_FIJAR", "MESSAGEID_USUARIO_PENDIENTE"):
        assert marker not in section
    negation_phrases = (
        "no convierte el cierre manual en GREEN",
        "nunca se presenta como cierre automatico GREEN",
    )
    for phrase in negation_phrases:
        assert phrase in section
    stripped = section
    for phrase in negation_phrases:
        stripped = stripped.replace(phrase, "")
    assert "GREEN" not in stripped


def test_u01_declaration_route_keeps_exactly_seven_steps() -> None:
    section = _pp_section_normal()
    route = ".agent/runtime/pipeline_close/{pipeline_id}/declarations/{phase}.json"
    assert route in section
    for segment in ("pipeline_close", "{pipeline_id}", "declarations", "{phase}.json"):
        assert segment in section
    steps = re.findall(r"(?m)^(\d)\.\s", _pp_section())
    assert steps == [str(n) for n in range(1, 8)]


def test_u02_policy_schema_matches_declared_phase() -> None:
    from scripts.flight import declared_phase

    section = _pp_section_normal()
    assert "declared_phase.SCHEMA" in section
    assert declared_phase.SCHEMA == "pipeline-phase-declaration-v1"
    assert declared_phase.SCHEMA in section


def test_u03_declarations_are_only_for_guard_absent_k_or_l2() -> None:
    section = _pp_section_normal()
    assert "lector canonico valida K/L2 como `DECLARADO`" in section
    assert 'reason == "guard-absent"' in section
    assert "guard automatico esta ausente" in section
    assert "si el guard automatico existe y falla, no lo sustituye" in section


def test_u04_authority_fields_match_declared_phase_source() -> None:
    from scripts.flight import declared_phase

    section = _pp_section_normal()
    anchor = "los diez campos de autoridad que load_and_validate exige al cierre:"
    start = section.index(anchor)
    authority_sentence = section[start : section.index(".", start) + 1]
    fields = (
        "schema",
        "pipeline_id",
        "phase",
        "verdict",
        "target_guard",
        "target_sha",
        "reason",
        "user_message_id",
        "expires_at",
        "sha256",
    )
    assert "`verdict` (`DECLARADO`)" in authority_sentence
    source = Path(declared_phase.__file__).read_text(encoding="utf-8")
    for field in fields:
        assert f"`{field}`" in authority_sentence
        assert f'"{field}"' in source


def test_u05_withdrawal_waits_for_both_follow_ups_without_obsolete_claim() -> None:
    section = _pp_section_normal()
    assert (
        "unicamente cuando WOT-2026-398b y WOT-2026-398c esten integradas y verdes"
        in section
    )
    assert "recibo reproducible deje de requerir escritura manual" in section
    assert "la retirada no se decide por un messageId aislado" in section
    assert "WOT-2026-398b no esta integrada" not in section


def test_u06_new_policy_text_keeps_negative_green_and_placeholder_controls() -> None:
    section = _pp_section_normal()
    for marker in ("<", ">", "TODO", "POR_FIJAR", "MESSAGEID_USUARIO_PENDIENTE"):
        assert marker not in section
    allowed_negations = (
        "no convierte el cierre manual en GREEN",
        "nunca se presenta como cierre automatico GREEN",
    )
    stripped = section
    for phrase in allowed_negations:
        assert phrase in section
        stripped = stripped.replace(phrase, "")
    assert "GREEN" not in stripped


def test_c01_run_goes_before_the_full_suite_and_resume_after() -> None:
    """WOT-2026-566: el recibo exige PS terminado antes de que empiece la suite."""
    from scripts.flight import close_pipeline

    steps = dict(re.findall(r"(?ms)^(\d)\.\s(.*?)(?=^\d\.\s|\Z)", _pp_section()))
    before, after = _normal(steps["2"]), _normal(steps["3"])
    run, resume = "--cierre-vuelo run", "--cierre-vuelo resume"
    assert before.startswith(
        f"Antes de la suite completa, ejecutar `close_pipeline {run}`"
    )
    assert "resume" not in before
    assert "close_pipeline run" not in after and run not in after
    assert after.index("`--level all`") < after.index(f"`close_pipeline {resume}`")
    assert "PS tiene que acabar antes de que empiece la suite" in after
    for command in (run, resume):
        close_pipeline._parser().parse_args(
            ["--project-root", "D", "--pipeline", "x", *command.split()]
        )


def test_c02_step_six_and_every_close_command_pass_the_real_cli() -> None:
    """WOT-2026-566: el canon no manda ninguna orden de cierre que el CLI rechace."""
    from scripts.flight import close_pipeline

    _, _, step_six = _pp_section_normal().partition(" 6. ")
    step_six, _, _ = step_six.partition(" 7. ")
    assert "`close_pipeline --cierre-vuelo resume`" in step_six
    commands = re.findall(
        r"`close_pipeline ([^`]*--cierre-vuelo[^`]*)`", _pp_section_normal()
    )
    for command in commands:
        args = close_pipeline._parser().parse_args(
            ["--project-root", "D", "--pipeline", "x", *command.split()]
        )
        assert args.cierre_vuelo, command


_TBETA_SECTION_START = "#### Política operativa de 24 h post-push (WOT-2026-369e)"
_MEMORY_SECTION_START = "#### Memoria del cierre de pipeline"


def _tbeta_section() -> str:
    text = _read(_FLIGHT_PUSH_POLICY)
    start = text.index(_TBETA_SECTION_START)
    return text[start:]


def _tbeta_section_normal() -> str:
    return _normal(_tbeta_section())


def test_b01_tbeta_section_is_unique_with_eight_ordered_steps_distinct_from_239z() -> (
    None
):
    text = _read(_FLIGHT_PUSH_POLICY)
    assert text.count(_TBETA_SECTION_START) == 1
    section = _tbeta_section()
    steps = re.findall(r"(?m)^(\d)\.\s", section)
    assert steps == [str(n) for n in range(1, 9)]
    assert text.index(_TBETA_SECTION_START) > text.index(_PP_SECTION_START)


def test_b02_tbeta_requires_one_phrase_per_repo_for_exact_head() -> None:
    section = _tbeta_section_normal()
    assert (
        "una frase literal por repositorio: una para el motor y otra para el destino,"
        " ambas vinculadas al HEAD exacto"
    ) in section


def test_b03_tbeta_remote_advance_requires_new_phrase() -> None:
    section = _tbeta_section_normal()
    assert "remoto avanzó" in section
    assert "non-fast-forward" in section
    assert "non-fast-forward, se exige una frase nueva" in section
    assert "no se reutiliza" in section


def test_b04_tbeta_suite_watchdog_no_false_green() -> None:
    section = _tbeta_section_normal()
    for marker in ("<", ">", "TODO", "POR_FIJAR", "MESSAGEID_USUARIO_PENDIENTE"):
        assert marker not in section
    negation_phrases = (
        "no se presenta como GREEN",
        "nunca se declara GREEN afirmativo",
    )
    for phrase in negation_phrases:
        assert phrase in section
    stripped = section
    for phrase in negation_phrases:
        stripped = stripped.replace(phrase, "")
    assert "GREEN" not in stripped


def test_b05_tbeta_remits_to_t_alfa_and_127g_without_new_guard() -> None:
    section = _tbeta_section_normal()
    assert "WOT-2026-369d" in section
    assert "WOT-2026-127g" in section
    assert "remite" in section
    assert "scripts/" not in section


def test_b06_tbeta_memory_and_grouped_push_tied_to_authorization() -> None:
    section = _tbeta_section_normal()
    assert "memoria consolidada" in section
    assert "sin autorizacion de push vigente hoy" in section
    assert "se autoriza el push" not in section
    assert "push realizado" not in section
    assert "push en curso" not in section
    assert "push único y agrupado" in section
    assert "autorización humana explícita" in section


def test_tbeta_section_outside_memory_block_has_no_messageid_placeholder() -> None:
    text = _read(_FLIGHT_PUSH_POLICY)
    memory_start = text.index(_MEMORY_SECTION_START)
    pp_start = text.index(_PP_SECTION_START)
    tbeta_start = text.index(_TBETA_SECTION_START)
    tbeta_end = tbeta_start + len(_tbeta_section())
    assert memory_start < pp_start < tbeta_start
    assert tbeta_start >= pp_start or tbeta_end <= memory_start
    assert "\n" + _MEMORY_SECTION_START not in _tbeta_section()
    assert "MESSAGEID_USUARIO_PENDIENTE" not in _tbeta_section()


def test_582e_v12_memory_subsection_matches_runtime_contract() -> None:
    """Before: v-12 reads the bounded memory subsection of the policy.
    During: inspect its required sheet forms, CLI options and approval terms.
    After: every WOT-2026-582e contract phrase is present in that subsection.
    """
    text = _read(_FLIGHT_PUSH_POLICY)
    start_marker = "#### Memoria del cierre de pipeline"
    start = text.index(start_marker)
    end = text.index("\n#### ", start + len(start_marker))
    subsection = text[start:end]
    assert "HOJA_MEMORIA.md" in subsection
    assert "pipeline: <id>" in subsection
    assert "lecciones: <n>" in subsection.replace("sin lecciones: <motivo>", "")
    assert "sin lecciones: <motivo>" in subsection
    assert "--cierre" in subsection
    assert "--sin-cierre" in subsection
    assert "la APRUEBA el usuario" in subsection
    assert "90b32f19-5a31-4673-99ec-a983d9d2905d" in subsection
