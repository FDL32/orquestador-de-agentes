"""Tests for scripts/check_guard_wiring.py v4 (WOT-2026-024u).

The corpus (test_guard_wiring_corpus.py) is the executable spec of the FORM/POSITION
axis. This file holds the tests that need the REAL repo or the policy machinery:

  T-REAL-BASELINE : audit(REAL_REPO) is exactly the expected wired/unwired split.
                    A synthetic corpus models the easy cross-function case; only the
                    real repo has `guard_paths` (return-with-name) and the injected
                    callable. This is the test the three previous versions lacked.
  T-DEWIRING      : delete a guard's real call-site -> it must go UNWIRED (the twin
                    asymmetry). v3 was blind: prose kept it WIRED.
  T-DENOM         : the recursive denominator sees a guard in a subdir and the
                    declared no-prefix guards.
  T-FRONTIER      : the derived frontier includes what settings.json/imports reach,
                    and BOTH .yml and .yaml.
  T-SELFDOS       : printing the debt (KNOWN_UNWIRED lives in YAML, not this .py) does
                    not wire the declared guards.
  T-STALE / owners: the policy format-checks (conserved from v2).

Hermetic where it can be; explicitly a LIVE contract on the real repo where the point
IS the real repo (the failure mode WOT-2026-020q: a synthetic-only test is blind to
the boundary with the real tree).
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "check_guard_wiring", _ROOT / "scripts" / "check_guard_wiring.py"
)
cgw = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cgw)


# --------------------------------------------------------------------- helpers
def _motor(
    tmp_path: Path, files: dict[str, str], guards: list[str] | None = None
) -> Path:
    (tmp_path / "scripts").mkdir(exist_ok=True)
    for g in guards or []:
        (tmp_path / "scripts" / f"{g}.py").write_text("# guard\n", encoding="utf-8")
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    if not (tmp_path / ".pre-commit-config.yaml").exists():
        (tmp_path / ".pre-commit-config.yaml").write_text(
            "repos:\n  - repo: local\n    hooks:\n      []\n", encoding="utf-8"
        )
    return tmp_path


_EMPTY_POLICY = {"known_unwired": {}, "extra_guards": {}, "wired_via": {}}


# ---------------------------------------------------------------- T-REAL-BASELINE
# The guards genuinely wired in the real repo, each verified against its call-site.
# The COUNT is not the invariant -- the SAME set is (a classifier that drops a real
# call-site and picks up a bogus one prints the same number).
EXPECTED_WIRED_REAL = {
    "guard_co_agent_tool",  # cableado en .claude/settings.json
    "guard_canon_first",  # cableado en .claude/settings.json
    "check_pipeline_close_receipt",
    "render_asignaciones",
    "guard_model_level",
    # WOT-2026-171a: cableado via hook local always_run en .pre-commit-config.yaml.
    "check_counter_budget_gate",
    # WOT-2026-143h: cableado via hook local always_run en .pre-commit-config.yaml.
    "check_cold_script_imports",
    # WOT-2026-216c: cableado via hook local always_run en .pre-commit-config.yaml.
    "check_memory_admission",
    # WOT-2026-251b: cableado via hook en .pre-commit-config.yaml (deteccion AST de 1 salto)
    "check_test_load_independence",
    # WOT-2026-044m: cableado via hook local en .pre-commit-config.yaml
    "check_prompt_gitignored_paths",
    "pretooluse_bash_wait_guard",
    "guard_bash_env_dump",  # WOT-2026-265b: cableado via hook Bash en .claude/settings.json.
    # WOT-2026-040z: cableado via hook propio pre-push en .pre-commit-config.yaml
    "check_push_authority",
    "check_agent_write_enforced",  # WOT-2026-048h: cableado via import estatico en prepush_check.py::run_agent_write_enforced_check (closeout, BLOQUEANTE)
    "check_ensemble_profile_catalog",  # WOT-2026-222a: cableado via import estatico en prepush_check.py::run_ensemble_profile_catalog_check (closeout, WARN -- nace WARN porque no existe aun una captura programada de opencode/kilo models)
    "check_pilares_views_fresh",  # WOT-2026-219b: cableado en integrate_ticket.py y prepush_check.py.
    "check_agents_accessible",
    "check_dod_metric_freshness",  # WOT-2026-070k: cableado via run_dod_metric_freshness_check en prepush_check.py (closeout, WARN -- informe de cifras sin ancla; el modo fail-closed sigue standalone)  # WOT-2026-026e(A7): cableado por import en preflight_codeonly_pipeline.py
    # WOT-2026-026x: cableado via import ESTATICO en
    # prepush_check.py::run_collaboration_state_clean_check (closeout, BLOQUEANTE).
    # No es falso-WIRED: el call-site existe y el guard tiene mutaciones propias
    # (M-track / M-declare) en tests/unit/test_check_collaboration_state_clean.py.
    "check_collaboration_state_clean",
    # WOT-2026-074x (DoD a): cableado via import ESTATICO en
    # prepush_check.py::run_state_integrity_check (closeout, BLOQUEANTE con
    # escape declarado -- ancla persistida .agent/runtime/state_integrity.json;
    # las rotaciones legitimas declaran su mengua via --update --reason).
    # Revision anti-falso-WIRED: el guard corre sobre fixture real y su
    # truncacion sin declarar muerde (mutation-verify A/B del ticket).
    "check_state_integrity",
    # WOT-2026-074x (DoD b): cableado via import ESTATICO en
    # prepush_check.py::run_audit_skips_check (closeout, BLOQUEANTE -- el
    # motivo de cada skip del sello (-rs -> last-run.log) y su declaracion
    # skip-declarations.json del run sellado; sin declaracion = FAIL).
    # Revision anti-falso-WIRED: fixture real muerde (mutation-verify C).
    "check_audit_skips",
    "check_backlog_commits_landed",  # WOT-2026-024q: cableado via import estatico en agent_controller.py::_ticket_landed_by_archived_commit (retirado de known_unwired)
    "check_backlog_contract",
    # WOT-2026-027e: cableado via import estatico en
    # prepush_check.py::run_backlog_contract_check (closeout, WARN --
    # fantasma/colgante en la celda "Depende de" es un hueco de registro,
    # no motivo de bloquear un cierre).
    # WOT-2026-068y: cableado via import ESTATICO en
    # prepush_check.py::run_backlog_debt_ownership_check (closeout, BLOQUEANTE
    # para deuda nueva sin dueno o grandfather expirado -- mismo punto donde
    # corre check_guard_wiring's propio orphan check hermano, WOT-2026-026v).
    "check_backlog_debt_ownership",
    "check_backlog_dependency_graph",
    # WOT-2026-054m: cableado via import estatico en
    # prepush_check.py::run_backlog_admission_check (closeout, BLOQUEANTE --
    # el gate nace bloqueante: sin deuda que amnistiar, rango real 0 commits).
    "check_backlog_admission",
    "check_last_run_untracked",  # WOT-2026-073c: cableado via import estatico en prepush_check.py (closeout, bloqueante)
    # WOT-2026-040g: cableado via import de nivel de funcion en
    # session_closeout.py::_step_report_non_attributable_rounds
    # (`from scripts.ensemble_dispatch import _read_scorecard`), que mete
    # ensemble_dispatch.py en la frontera derivada de self_running_paths. Dentro
    # de ese fichero ya alcanzable, `spec_from_file_location("check_bundle_receipts",
    # ...)` (:4962) es posicion de ejecucion real. Retirado de known_unwired tras
    # bucle adversarial (biseccion + sandbox + control negativo, 2026-10-12).
    "check_bundle_receipts",
    # WOT-2026-040g: mismo mecanismo que check_bundle_receipts -- el import LAZY
    # `from scripts.check_loop_bundle_protocol import check_bundle` (dentro de
    # cmd_loop_round, ensemble_dispatch.py:6538) vive en un fichero que ya es
    # FRONTERA desde que session_closeout.py:2357 importa ensemble_dispatch.
    # Retirado de wired_via tras el mismo bucle adversarial.
    "check_loop_bundle_protocol",
    # WOT-2026-067n: cableado via import estatico en
    # prepush_check.py::run_launch_prompt_paths_check (closeout, WARN -- 2 de 3
    # prompts vivos ya violan la regla antes de la barrera: rojo heredado).
    "check_launch_prompt_paths",
    # WOT-2026-067z: cableado via import estatico en
    # prepush_check.py::run_builder_prompt_obligations_check (closeout, WARN --
    # nace WARN porque la deuda del corpus ya existe, medida 2026-10-11: 23
    # prompts declaran el cid y 73 hallazgos; 4 omiten --mark-ready por
    # completo). Punto de enganche TEMPRANO (redaccion->lanzamiento) declarado
    # MANUAL en el docstring del guard; este es el punto de CIERRE. Vara propia
    # ejecutada: check_guard_wiring sobre el arbol real con el guard nuevo ->
    # 0 UNDECLARED (54 wired).
    "check_builder_prompt_obligations",
    # WOT-2026-067m: cableado via import ESTATICO en
    # prepush_check.py::run_arranques_index_check (closeout, BLOQUEANTE). Cuadra
    # `arranques/_archive/` con su `INDEX.md` en AMBAS direcciones (DEC-067L-002:
    # el indice es BARRERA, no norma). Patron del precedente
    # check_flight_plan_collision: guard del motor que corre sobre el project_root
    # del destino. El guard vive en un modulo `check_*` (no dentro de
    # archive_arranques.py) para que el AST lo alcance: `find_guards` solo censa
    # stems con prefijo check_/validate_/guard_ (check_guard_wiring.py:139-140).
    "check_arranques_index",
    # WOT-2026-055s: cableado via import ESTATICO en
    # prepush_check.py::run_arranque_material_paths_check (closeout, BLOQUEANTE --
    # censo de la raiz al nacer: 0 ficheros gobernados, sin deuda historica que
    # amnistiar). Detecta material ARRANQUE_/ENCARGO_/PROPUESTA_/INCIDENT_ mal
    # colocado en la RAIZ del destino (DoD (c); control negativo DoD (d) sobre
    # reports/ fijado en tests/unit/test_check_arranque_material_paths.py).
    "check_arranque_material_paths",
    # WOT-2026-054g: cableado via import ESTATICO en
    # prepush_check.py::run_operational_artifact_paths_check (closeout,
    # BLOQUEANTE -- el baseline absorbe la deuda historica medida, 121
    # ficheros/918 hits, asi que no hay falso-rojo heredado que amnistiar).
    "check_operational_artifact_paths",
    # WOT-2026-053i: cableado via import estatico en
    # prepush_check.py::run_ghost_ticket_ids_check, invocado en la secuencia de
    # closeout junto a run_backlog_contract_check. NO es falso-WIRED: verificado
    # con MUTACION sobre el arbol real -- retirando la fila de `WOT-2026-053f`
    # del archive, el guard sale exit 1 nombrando el id y su commit (`05df89c`);
    # restaurada la fila, exit 0. No bloqueante por decision declarada (un
    # fantasma es fallo de REGISTRO, no de codigo).
    "check_ghost_ticket_ids",
    # WOT-2026-090p: cableado en .pre-commit-config.yaml (hook local
    # `entry: uv run python scripts/check_prompt_load_bearing_refs.py`). No es
    # falso-WIRED: el call-site es real y su test de mutacion propio
    # (tests/unit/test_check_prompt_load_bearing_refs.py) muerde.
    "check_prompt_load_bearing_refs",
    # WOT-2026-059f: retirado de `wired_via` en guard_wiring_policy.yaml (declaracion
    # manual stale); el AST de 1-hop lo alcanza por su cuenta via el call-site real
    # `install_agent_system.py:1421::from scripts.check_gitleaks_seed_divergence
    # import warn_on_seed_divergence` -- verificado por grep contra el fichero real,
    # no es falso-WIRED.
    "check_gitleaks_seed_divergence",
    # WOT-2026-440g: retirado de `wired_via` en guard_wiring_policy.yaml porque
    # integrate_ticket.py importa cola_pytest.py, que importa registry_ops.py, y el
    # AST de frontera ya lo alcanza.
    "check_cell_conformance",
    "check_batch_run_accounting",  # WOT-2026-025k: cableado via import estatico en batch_destination_controller.py::_batch_run_orphan_gsr_tickets y prepush_check.py::run_batch_run_accounting_check (closeout, WARN)
    "check_claude_settings_portability",
    # WOT-2026-046f: cableado en pre-commit con stages: [commit-msg] MAS
    # default_install_hook_types: [pre-commit, pre-push, commit-msg] -- sin esa
    # segunda mitad `pre-commit install` no instala el hook y el guard seria una
    # norma, no una barrera. NO es falso-WIRED: verificado en la ruta productiva
    # con `git commit` real, par de exit-codes literal -- mensaje con mojibake ->
    # "check commit message encoding ... Failed" y HEAD NO avanza; mensaje limpio
    # -> Passed y el commit aterriza (3dad216 es ese control negativo).
    "check_commit_message_encoding",
    # WOT-2026-022a: cableado en pre-commit con stages: [commit-msg], misma
    # arista que check_commit_message_encoding. NO es falso-WIRED: verificado
    # por mutation con par de exit-codes literal -- mensaje con
    # `Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>` -> exit 1;
    # sin trailer o con identidad humana/generica -> exit 0.
    "check_model_id_crystallization",
    # Gate de crecimiento de la cuspide: cableado en .pre-commit-config.yaml
    # con tres hooks (pre-commit early warning, commit-msg BLOCK, post-commit
    # telemetria). Las tres entradas declaran el script en `entry:`; el
    # baseline por-arista no necesita fila nueva (el guard es NUEVO y cableado).
    "check_cuspide_growth_and_drift",
    "check_commit_worktree",
    "check_closeout_reconciliation",  # WOT-2026-024w: cableado en prepush_check.py (closeout, WARN/STRICT)
    # WOT-2026-047v: cableado en .pre-commit-config.yaml (pre-commit always_run).
    # NO es falso-WIRED: verificado por mutation-to-prove sobre el arbol real con
    # par de exit-codes literal -- guard sobre el recolector con una invocacion
    # `ruff check .` sin --no-fix -> exit 1; con --no-fix en AMBAS invocaciones
    # (:418, :519) -> exit 0.
    "check_collector_ruff_nofix",
    "check_contract_backlog_reconcile",  # WOT-2026-024e: cableado en prepush_check.py (closeout, WARN/FAIL)
    # WOT-2026-042z (r4): cableado en .pre-commit-config.yaml (pre-commit, always_run,
    # stages: [pre-commit]). Hook `check-contract-full-read` que invoca
    # `uv run python scripts/check_contract_full_read.py` -- corre en cada commit.
    # WIRED verificado: check_guard_wiring lo clasifica como wired; hook real en
    # .pre-commit-config.yaml (entry: uv run python scripts/check_contract_full_read.py).
    "check_contract_full_read",  # WOT-2026-042z: cited prompt => fully read (barra muesteo silencioso)
    "check_dec_receipt",  # WOT-2026-042x: cableado en prepush_check.py::run_dec_receipt_check (closeout). Barrera de la NORMA de 042w (recibo DEC en las fichas de diseno). No es falso-WIRED: mutation-verify con par de exit-codes literal sobre la invocacion REAL (1 sin recibo / 1 con DEC-<id> inexistente -> 0 con `DEC-no-aplica: <motivo>`), y 14/14 fichas reales del destino degradan a WARN por el grandfathering.
    "check_deliverables_exist",
    # WOT-2026-042u: cableado via import ESTATICO en
    # prepush_check.py::run_inbox_drainage_check (closeout, 6o). NO es falso-WIRED:
    # la arista real medida con wiring_edges() es {prepush_check.py} y el par de
    # des-cableado corre en el mutation-verify del MANAGER_REVIEW (retirar la linea
    # del registro -> el guard es nuevo+unwired+undeclarado -> rc=1 "1 UNDECLARED",
    # clase medida precedentemente en G4/042m sobre el mismo mecanismo). No tiene
    # entrada en wired_via A PROPOSITO: con el AST alcanzando, anadirla seria una
    # declaracion STALE que el propio gate caza (formula measure en su codigo).
    "check_inbox_drainage",
    "check_destination_pii_leak",  # WOT-2026-020t: cableado en prepush_check.py (closeout, WARN/FAIL)
    # WOT-2026-049c: NO es falso-WIRED, pero su `wired` es ACOTADO y hay que leerlo asi.
    # Declarado en extra_guards porque no lleva prefijo check_/validate_/guard_ y por eso
    # `find_guards()` NUNCA lo censaba (medido: in-censo False sin declarar / True con ello);
    # el exit 0 previo no lo aprobaba, es que no lo veia. Call-sites REALES verificados:
    # scripts/closeout_steps/gates.py:54,70,71,120 (step_prepush_check -> run_script_fn), y
    # session_closeout.py:921-923 CORTA el cierre si status == "FAIL" (probe: --session-close
    # --force con arbol sucio -> exit 1, report `| 3 | prepush_check | FAIL | Yes |`).
    # ALCANCE del "wired": alcanzable desde `session_closeout`, NO "corre solo ante cualquier
    # publicacion" -- un `git push` directo NO lo ejecuta (probe en remoto bare aislado: 9 hooks
    # de pre-push, prepush_check ausente de toda la salida). Si el contrato que se quiere es
    # "bloquea el push directo", el estado correcto seria unwired + deuda declarada; esa es una
    # decision de politica pendiente del operador, declarada en la ficha de WOT-2026-049c.
    "prepush_check",
    "check_destino_publish_ready",  # WOT-2026-024w (colateral): wired via check_motor_destination_integration en prepush
    "check_distributable_planning_clean",  # WOT-2026-024h(C4'): cableado via import estatico en prepush_check.py::run_distributable_planning_check (closeout, BLOQUEANTE). No es falso-WIRED: mutation-verify con par de exit-codes literal (0 limpio -> 1 al re-anadir un contrato WOT real a la superficie distribuible).
    "check_distribution_agnostic",  # WOT-2026-024z(d): cableado en pre-commit (entry: uv run python)
    "check_distribution_boundary",  # WOT-2026-025i: cableado en pre-commit (entry: uv run python)
    "check_encoding_guard",
    "check_flight_plan_collision",  # WOT-2026-027h: cableado via import estatico en prepush_check.py::run_flight_plan_collision_check (closeout, WARN). Check HERMANO de validate_batch_dag: colision inter-plan en queued/. Endurecer a bloqueante: 040r.
    "check_flight_plans_index",  # WOT-2026-042c: cableado via import estatico en prepush_check.py::run_flight_plans_index_check (closeout, WARN).
    # WOT-2026-069a: cableado via import ESTATICO en
    # agent_controller.py::_handle_validate (preflight: FAIL para plan activo NO
    # terminal con ruta del FLT ignorada en el repo que resuelve
    # `delivery_authority`; SKIP nombrado para plan terminal o seed-neutral). NO
    # es falso-WIRED: mutation-verify en tests/unit/test_check_flt_versionable.py
    # (ruta ignorada -> FAIL nombrando la regla) y el wiring en
    # tests/test_agent_controller.py::TestFltVersionableGateWiring.
    "check_flt_versionable",
    "check_guard_wiring",
    # WOT-2026-167a: cableado via hook local always_run en .pre-commit-config.yaml.
    "check_guard_denominator_policy",
    # WOT-2026-185a: cableado via hook local always_run en .pre-commit-config.yaml.
    "check_user_order_authority",
    "check_handoff_committed",  # WOT-2026-040t(P1): cableado en prepush_check.py (closeout, BLOQUEANTE)
    # Diseno v6 (2026-10-23): cableado via import de nivel de funcion en
    # prepush_check.py::run_hook_delivery_check (todo push, WARN, Claude-only).
    # Mutaciones propias en tests/unit/test_check_hook_delivery.py.
    "check_hook_delivery",
    "check_handoff_state_sha",  # WOT-2026-024t(s2): cableado en prepush_check.py (closeout, WARN/FAIL)
    # WOT-2026-089e: cableado via `_run_script("check_memory_health.py")` en
    # scripts/closeout_steps/memory_health.py, paso `memory_health` de
    # `--session-close` (session_closeout.py). Call-site verificado: quitar esa
    # llamada pone en rojo TestWOT2026089eMemoryHealthStep (WARN, no bloqueante).
    "check_memory_health",
    "check_loop_execution",  # WOT-2026-040b: cableado via import estatico en prepush_check.py::run_loop_execution_check (closeout, WARN). Barrera de ejecucion del bucle 1->9->2.
    "check_unblock_trace",  # WOT-2026-231d: cableado via import estatico en prepush_check.py (closeout, BLOQUEANTE).
    "check_motor_destination_integration",  # WOT-2026-024w: cableado en prepush_check.py (closeout, WARN/STRICT)
    "check_no_history_truncation",
    # WOT-2026-042m: cableado via import estatico en
    # prepush_check.py::run_prompt_wired_invocations_check (closeout, WARN).
    # DETECTOR de la huella de una instruccion sin invocador automatico en
    # prompts/skills (cruza citas de fichero contra el veredicto WIRED del
    # propio modulo). NO es un gate de cumplimiento (ficha).
    "check_prompt_wired_invocations",
    "check_portable_memory_archive_schema",  # WOT-2026-035b: cableado en .pre-commit-config.yaml (always_run) + prepush_check.py
    # WOT-2026-113a: cableado via import de nivel de funcion en
    # bus/review_bridge.py::ReviewBridge._check_role_models_distinct
    # (`import scripts.check_role_models_distinct`), llamado desde
    # run_manager_review_cycle justo antes de la revision de la Capa 1.5.
    # review_bridge.py entra en la frontera derivada via el import estatico
    # de scripts/manager_review_bridge.py (declarado en _DECLARED_ROOTS: lo
    # spawnea bus/supervisor.py como subprocess detached, no como import, asi
    # que el cierre estatico no lo alcanzaba sin declararlo).
    "check_role_models_distinct",
    "check_ruff_hook_scope",  # WOT-2026-024w: cableado en .pre-commit-config.yaml (always_run)
    # WOT-2026-055c: cableado via import estatico en prepush_check.py::run_seal_staleness_check (closeout, WARN). NO es falso-WIRED: mutation-verify con par de exit-codes literal (rama de pertenencia del guard desactivada -> el test de flight cae; restaurada -> 18 passed). Regimen WARN por coherencia con run_batch_run_accounting_check: reconcilia recibos start_context_isolation ya en disco, nunca bloquea por si solo.
    "check_seal_staleness",
    "check_skill_collisions",  # WOT-2026-024w: cableado en .pre-commit-config.yaml (always_run)
    "check_ticket_nomenclature",  # WOT-2026-024w: cableado en .pre-commit-config.yaml (always_run)
    "validate_agent_config",  # WOT-2026-044w: cableado en .pre-commit-config.yaml (hook validate-agent-config, always_run)
    # WOT-2026-089h-1: cableado via import estatico en validate_agent_config.py
    # (hook pre-commit validate-agent-config, always_run); su test fija que main()
    # sale 1 ante un endpoint active sin clasificar.
    "check_ensemble_registry_classification",
    # WOT-2026-026t DoD-(c): cableado en .pre-commit-config.yaml (always_run,
    # stages: [pre-commit]). WIRED verificado a mano ademas del parseo: el hook
    # `check-stale-operational-note` invoca el script en cada commit, y su
    # mutation-verify demuestra que muerde (nota-prohibicion sin fecha -> rc=1).
    "check_stale_operational_note",
    # WOT-2026-026t: cableado en .pre-commit-config.yaml (hook
    # `check-suite-freshness`, always_run, stages: [pre-commit]). Es un AVISO, no
    # una barrera de correccion -- exit 0 SIEMPRE --, pero entra en el set WIRED
    # igual: el criterio de este baseline es "lo invoca un camino que corre solo",
    # no "bloquea". Su mutation-verify vive en test_check_suite_freshness.py.
    "check_suite_freshness",
    # WOT-2026-NOTICKET-lock-suite: cableado en .pre-commit-config.yaml (hook
    # `check-suite-running`, always_run, stages: [pre-commit]). Hermano de
    # check_suite_freshness (mismo AVISO-no-bloqueo, exit 0 SIEMPRE), pero mide lo
    # contrario: una suite canonica ACTIVAMENTE corriendo ahora mismo (lock PID vivo
    # en runtime/pytest-safe/pytest.lock), no una ya terminada. Su mutation-verify
    # vive en test_check_suite_running.py.
    "check_suite_running",
    "check_worktree_topology",
    "delivery_hygiene_check",  # v4: denominador ve el guard sin prefijo, y lo cabla
    # WOT-2026-089x (Correccion E, PROPUESTA_mejoras_protocolo_mensajeria_20261009.md
    # Seccion 5.quater): entrada INDEPENDIENTE en `.claude/settings.json` bajo
    # `PreToolUse`/`Write|Edit|MultiEdit` (opcion b del arranque v7 -- NO extiende
    # `claude_guard_entry.py`, que solo despacha a `guard_paths.py`). El AST de
    # `_settings_py_literals` alcanza el literal `.py` en el `command` del shim y
    # resuelve `.agent/hooks/guard_channel_identity.py` -> wired real, no deuda.
    # Mutation-verify: `tests/test_guard_channel_identity.py` (12 casos, incluye
    # las DOS direcciones del prefijo H1 -- `90`->`90b` y `90b`->`90`).
    "guard_channel_identity",
    "guard_paths",
    "validate_batch_dag",  # WOT-2026-027h: wired via import estatico -- check_flight_plan_collision.py hace `from validate_batch_dag import _normalize_surface`, y ese check hermano corre en prepush closeout. Retirado de guard_wiring_policy.yaml (era declared-debt de WOT-2026-038b).
    "validate_all",
    "validate_contract_formation",  # WOT-2026-023m(c): cableado via import estatico en prepush_check.py::run_contract_formation_check (closeout; valida el CF triple del motor)
    "validate_observations",  # WOT-2026-035b: cableado via import estatico en check_portable_memory_archive_schema.py (retirado de known_unwired)
    "validate_ticket_prose",
    # WOT-2026-104b: cableado como hook pre-commit en .pre-commit-config.yaml
    # (id check-process-decision-search, files: prompts/**/*.md,
    # .claude/rules/**/*.md, AGENTS.md, CLAUDE.md).
    "check_process_decision_search",
    # WOT-2026-114d: cableado como hook pre-commit en .pre-commit-config.yaml
    # (id check-reference-keys, entry: uv run python
    # scripts/check_reference_keys.py) -- valida toda cita [X#] en AGENTS.md
    # contra docs/registry/reference_keys.md.
    "check_reference_keys",
    # WOT-2026-117a: cableado via import estatico en
    # run_pytest_safe.py ("from scripts.check_manager_role_for_suite import
    # ..."), bloquea --level all si TURN.md declara un rol no-Manager
    # (exencion explicita para run_gates_dispatch.py).
    "check_manager_role_for_suite",
    # Cableado como DOS hooks pre-commit en .pre-commit-config.yaml (fases
    # pre-commit y commit-msg, entry: uv run python
    # scripts/check_override_registry.py --phase <fase>) -- valida el
    # registro de overrides del motor (expiry barrido por proceso real,
    # exit 1 si hay deuda sin declarar).
    "check_override_registry",
    # WOT-2026-090d: cableado via import estatico en
    # prepush_check.py::run_prompt_line_budget_check -- BLOQUEANTE, verifica
    # que los prompts normativos (NORMATIVE_PROMPTS) declaran y respetan su
    # line_budget. Nace sin deuda heredada (ambos prompts ya cumplen en el
    # mismo commit que introduce el campo).
    "check_prompt_line_budget",
    # WOT-2026-054d: cableado via import ESTATICO en
    # prepush_check.py::run_escalation_receipt_resolution_check (closeout) --
    # `from scripts.check_escalation_receipt_resolution import
    # EXIT_EMPTY_UNIVERSE` (linea 3861) deja el modulo alcanzable por el AST
    # de 1-hop, y la propia funcion se invoca desde el recolector de gates
    # del closeout (linea 4743). Hermana de `run_dec_receipt_check` (mismos
    # dos buzones, mismo patron de grandfathering), audita que un placeholder
    # REEJECUTABLE de una ficha de escalado se resolvio a UN SOLO fichero, no
    # a dos distintos en sesiones distintas. Baseline actualizado 2026-10-24
    # tras `test_real_repo_wired_set_is_exactly_expected` detectarlo como
    # EXTRA -- el guard se cableo en el commit que lo introdujo y nadie
    # actualizo este set despues.
    "check_escalation_receipt_resolution",
    # WOT-2026-129l: cableado via import ESTATICO en
    # prepush_check.py::run_settings_canonical_drift_check (closeout, WARN --
    # avisa si el diff de push altera comandos canonicos de hooks). NO es
    # falso-WIRED: `from scripts.check_settings_canonical_drift import main
    # as drift_main` (prepush_check.py:963) es el call-site real, invocado
    # desde el recolector de gates del closeout (linea 4770). Mismo patron que
    # check_escalation_receipt_resolution arriba -- el guard se cableo en el
    # commit que lo introdujo y nadie actualizo este set despues.
    "check_settings_canonical_drift",
    # WOT-2026-136d(A): cableado via import ESTATICO en
    # scripts/closeout_steps/gates.py::step_roster_matches_acting_thread,
    # invocado desde session_closeout.py::_step_roster_matches_acting_thread
    # (closeout de agent_controller.py --session-close, bloqueante con FLIGHT_ROSTER_PATH
    # exportado). Mismo patron que check_escalation_receipt_resolution y
    # check_settings_canonical_drift arriba -- el guard se cableo en el commit que
    # lo introdujo (00a01d84) y nadie actualizo este set despues; detectado como
    # EXTRA por test_real_repo_wired_set_is_exactly_expected y corregido en
    # WOT-2026-136j.
    "check_roster_matches_acting_thread",
    # WOT-2026-136m: cableado via el literal "flight/check_quota_index_drift.py" en
    # scripts/closeout_steps/gates.py::step_quota_index_drift, invocado desde
    # session_closeout.py::_step_quota_index_drift (paso de closeout de solo lectura,
    # NO bloqueante: PASS/WARN/NOT_VERIFIED, omitido en dry-run). Vive en scripts/flight/:
    # find_guards lo descubre por rglob y _path_tokens_in reduce la subruta al basename.
    "check_quota_index_drift",
    # WOT-2026-153k: cableado via la constante `_LATIDO_CHECK = "flight/check_latido_alert_wiring.py"`
    # pasada a `run_script_fn` en scripts/closeout_steps/gates.py::step_latido_alert_wiring,
    # invocado desde session_closeout.py::_step_latido_alert_wiring (cierre FINAL, BLOQUEANTE
    # con roster; SKIP sin roster o en dry-run). Vive en scripts/flight/ (mismo patron que
    # check_quota_index_drift). Verifica que los latidos del vuelo invocan el mecanismo de
    # avisos del motor; el consumidor durante el vuelo (B2) es el propio latido con --alert.
    "check_latido_alert_wiring",
    # WOT-2026-157c: cableado como extra_guard en scripts/guard_wiring_policy.yaml
    # (`review_level: scripts/flight/review_level.py`). Call-site REAL:
    # scripts/flight/integrate_ticket.py:266 importa Classification y :271 ejecuta
    # el script como subproceso con el literal "scripts/flight/review_level.py"
    # (puerta review_level de la integracion). NO es falso-WIRED: import y literal
    # existen en el fichero real. 157c cableo el guard y no actualizo este
    # snapshot; este mismo test lo detecto como EXTRA.
    "review_level",
    # WOT-2026-215b: hook Stop declarado en extra_guards y cableado en settings.json.
    "native_stop_hook",
    # WOT-2026-227e: lo carga registry_ops.py (`_load_asiento_relevo`) en el alta de
    # una IM o un TR. registry_ops esta en la frontera, asi que no se declara en
    # guard_wiring_policy.yaml.
    "check_asiento_relevo",
}


def test_real_repo_wired_set_is_exactly_expected():
    """T-REAL-BASELINE. The decisive test: a synthetic corpus passed 32/32 while the
    real repo still lost guard_paths (return-with-name). Only the real repo exercises it."""
    wired, _unwired = cgw.audit(_ROOT)
    got = set(wired)
    missing = EXPECTED_WIRED_REAL - got  # un call-site real que dejo de verse
    extra = got - EXPECTED_WIRED_REAL  # algo nuevo, sospechoso de falso-WIRED
    assert not missing, (
        f"falso-UNWIRED (regresion sobre codigo vivo): {sorted(missing)}"
    )
    assert not extra, f"WIRED nuevo, revisar si es falso-WIRED: {sorted(extra)}"


def test_real_repo_audit_is_clean():
    """main() sobre el repo real -> rc 0 (exit real via subprocess, nunca tras un pipe)."""
    r = subprocess.run(
        [sys.executable, str(_ROOT / "scripts" / "check_guard_wiring.py")],
        cwd=_ROOT,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr


# --------------------------------------------------- WOT-2026-044w (policy real)
_POLICY_REAL = cgw._load_policy()
_BY_DESIGN_REAL = {
    g: str(o)
    for g, o in _POLICY_REAL["known_unwired"].items()
    if str(o).startswith(cgw._BY_DESIGN)
}


@pytest.mark.parametrize("guard", sorted(_BY_DESIGN_REAL))
def test_real_by_design_entries_carry_a_reasoned_motive(guard):
    """Control negativo/forma: un BY-DESIGN reducido al prefijo (o a una frase hueca)
    pasa `_bad_owners` y deja de exigir cableado sin decir por que. Ningun BY-DESIGN
    de la policy REAL puede ser un prefijo desnudo."""
    motive = _BY_DESIGN_REAL[guard][len(cgw._BY_DESIGN) :].strip()
    assert len(motive) >= 80, f"{guard}: BY-DESIGN sin motivo razonado: {motive!r}"


def test_038f_census_policy_declaration_discriminates_mutation(
    tmp_path, monkeypatch, capsys
):
    """La policy real declara el censo y una copia mutada pierde esa declaracion."""
    motor = _motor(
        tmp_path,
        {"scripts/census_dogfooding_narrative.py": "# guard\n"},
    )
    policy_path = motor / "scripts" / "guard_wiring_policy.yaml"
    policy_text = (_ROOT / "scripts" / "guard_wiring_policy.yaml").read_text(
        encoding="utf-8"
    )
    if "  census_dogfooding_narrative:" not in policy_text:
        policy_text = policy_text.replace(
            "wired_via:\n",
            "  census_dogfooding_narrative: scripts/census_dogfooding_narrative.py\n\n"
            "wired_via:\n",
            1,
        )
    policy_text, wired_removed = re.subn(
        r"(?ms)^wired_via:\n(?:^(?:[ \t]+.*|[ \t]*#.*)\n?)*",
        "wired_via: {}\n",
        policy_text,
        count=1,
    )
    assert wired_removed == 1, "la mutacion debe quitar el bloque wired_via una vez"
    policy_path.write_text(policy_text, encoding="utf-8")
    baseline_path = motor / "baseline.yaml"
    baseline_path.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy_path)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline_path)
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)

    mutant, removed = re.subn(
        r"\n  # WOT-2026-038f:[^\n]*\n"
        r"  census_dogfooding_narrative: >-\n"
        r"(?:    .*\n)+",
        "\n",
        policy_text,
        count=1,
    )
    assert removed == 1, "la mutacion debe eliminar la entrada known_unwired"
    policy_path.write_text(mutant, encoding="utf-8")
    assert cgw.main(["--motor-root", str(motor)]) == 1
    mutant_output = capsys.readouterr().out
    assert "1 UNDECLARED" in mutant_output
    assert "census_dogfooding_narrative" in mutant_output

    policy_path.write_text(policy_text, encoding="utf-8")
    assert cgw.main(["--motor-root", str(motor)]) == 0
    restored_output = capsys.readouterr().out
    assert "0 UNDECLARED" in restored_output


def test_044w_dispositions_in_real_policy():
    """Disposicion de los 5 guards ticket-owned (WOT-2026-044w): cada rama del DoD
    tiene su aserto; revertir cualquiera de las 5 entradas pone este test rojo."""
    known = _POLICY_REAL["known_unwired"]
    # (1) cableado: ya no se declara como deuda ni como via
    assert "validate_agent_config" not in known
    assert "validate_agent_config" not in _POLICY_REAL["wired_via"]
    # (2) BY-DESIGN por naturaleza, con la admision de que nadie lo cita
    assert str(known["check_archive_hygiene"]).startswith(cgw._BY_DESIGN)
    assert "NINGUN prompt" in known["check_archive_hygiene"]
    # (3) la formula de la ficha: unwired EN FRONTERA, nunca "sin cablear" a secas
    assert str(known["check_prompt_bias"]).startswith(cgw._BY_DESIGN)
    assert "unwired en frontera" in known["check_prompt_bias"]
    # (4) aplazamiento != diseno: sigue siendo deuda, con el dueno VIVO de seguimiento
    closure_owner = known["check_closure_adversarial_pass"]
    assert closure_owner == "WOT-2026-121a"
    pii_owner = known["check_pii_tracked"]
    assert str(pii_owner).startswith(cgw._BY_DESIGN)
    assert "Redes_Sociales" in pii_owner
    assert "tools/pre_commit_check.py::verificar_pii_tracked()" in pii_owner
    # (5) 044w lo dejo como deuda de 034c; WOT-2026-070k (aterrizado despues) lo cablea:
    # ya no es deuda declarada (su entrada de policy se retiro).
    assert "check_dod_metric_freshness" not in known


def test_validate_agent_config_wired_from_precommit_and_dewiring_is_caught(tmp_path):
    """POSITIVO en el repo real: el hook pre-commit es la arista de
    validate_agent_config. MUTACION en un motor sintetico: la misma config con el
    hook sin su script -> la arista desaparece (el guard volveria a UNWIRED)."""
    real = _ROOT / ".pre-commit-config.yaml"
    edges = cgw.wiring_edges(_ROOT)
    assert ".pre-commit-config.yaml" in edges.get("validate_agent_config", set()), (
        "validate_agent_config debe cablearse desde .pre-commit-config.yaml"
    )
    src = real.read_text(encoding="utf-8")
    literal = "scripts/validate_agent_config.py"
    assert literal in src, "el literal del hook ya no esta (test caducado)"
    motor = _motor(
        tmp_path,
        {".pre-commit-config.yaml": src.replace(literal, "scripts/OTRO_NO_GUARD.py")},
        guards=["validate_agent_config"],
    )
    assert not cgw.wiring_edges(motor, _EMPTY_POLICY).get("validate_agent_config"), (
        "des-cableado NO detectado: el guard sigue con arista tras quitar el hook"
    )


# ----------------------------------------------------------------- T-DEWIRING
DEWIRING_TARGETS = {
    # guard : (fichero, literal-a-romper, sustituto) -- borra el call-site REAL dejando
    # la prosa viva (docstring, mensaje de error). v3 seguia WIRED; v4 debe ir UNWIRED.
    "guard_paths": (
        ".agent/hooks/claude_guard_entry.py",
        "guard_paths.py",
        "OTRO_NO_GUARD.py",
    ),
}


@pytest.mark.parametrize("guard", sorted(DEWIRING_TARGETS))
def test_dewiring_is_caught(guard, tmp_path):
    """La asimetria gemela, ejecutada. Copiamos SOLO el fichero relevante a un motor
    sintetico minimo, rompemos el call-site real, y exigimos que _dewired lo cace.

    (No mutamos el repo real: WOT-2026-023x, un guard read-only no muta el arbol.)"""
    rel, literal, sub = DEWIRING_TARGETS[guard]
    src = (_ROOT / rel).read_text(encoding="utf-8")
    assert literal in src, f"el literal {literal} ya no esta en {rel} (test caducado)"

    # motor sintetico: el fichero mutado + la semilla que lo mete en frontera + el guard
    settings = (
        '{"hooks": {"PreToolUse": [{"hooks": [{"type": "command",'
        f' "command": "python {rel}"}}]}}]}}}}'
    )
    muted = src.replace(literal, sub)
    motor = _motor(
        tmp_path,
        {rel: muted, ".claude/settings.json": settings},
        guards=[],
    )
    # el guard existe en el motor (para estar en el denominador)
    (motor / ".agent" / "hooks" / f"{guard}.py").parent.mkdir(
        parents=True, exist_ok=True
    )
    (motor / ".agent" / "hooks" / f"{guard}.py").write_text(
        "# guard\n", encoding="utf-8"
    )

    edges = cgw.wiring_edges(motor, _EMPTY_POLICY)
    assert not edges.get(guard), (
        f"des-cableado NO detectado: {guard} sigue con arista {edges.get(guard)} tras "
        f"romper su unico call-site real (v3 era ciego a esto por la prosa viva)"
    )


def test_loop_execution_barrier_is_wired_from_prepush():
    """WOT-2026-040b, POSITIVO en el repo real: la barrera de ejecucion del bucle
    1->9->2 esta cableada desde prepush_check.py (import estatico). Si dejara de
    estarlo, `check_guard_wiring` la caeria como UNWIRED (la asimetria que este
    ticket EXTIENDE, no un subsistema nuevo)."""
    edges = cgw.wiring_edges(_ROOT)
    assert "scripts/prepush_check.py" in edges.get("check_loop_execution", set()), (
        "check_loop_execution debe estar cableado desde prepush_check.py: es la "
        "barrera de EJECUCION del bucle, no una norma en un prompt (WOT-2026-040b)."
    )


def test_231d_unblock_trace_is_wired_from_prepush():
    edges = cgw.wiring_edges(_ROOT)
    assert "scripts/prepush_check.py" in edges.get("check_unblock_trace", set())


def test_231d_unblock_trace_dewiring_is_detected(tmp_path):
    src = (_ROOT / "scripts" / "prepush_check.py").read_text(encoding="utf-8")
    assert "check_unblock_trace" in src
    muted = src.replace("check_unblock_trace", "other_unblock_guard")
    (tmp_path / "scripts").mkdir(parents=True)
    (tmp_path / "scripts" / "prepush_check.py").write_text(muted, encoding="utf-8")
    (tmp_path / "scripts" / "check_unblock_trace.py").write_text(
        "# guard\n", encoding="utf-8"
    )
    edges = cgw.wiring_edges(tmp_path, _EMPTY_POLICY)
    assert not edges.get("check_unblock_trace", set())


def test_loop_execution_dewiring_is_caught(tmp_path):
    """MUTATION del DoD de 040b, EJECUTADA: retirar TODAS las invocaciones de
    check_loop_execution de prepush -> el guard sale UNWIRED en un motor sintetico.

    Prueba que la barrera del bucle NO es solo prosa: son call-sites REALES que
    check_guard_wiring cuenta. Copiamos prepush_check.py con TODAS las lineas de
    import ROTAS y exigimos que _python_invocations ya no vea el guard.

    WOT-2026-055p anadio un SEGUNDO import estatico del mismo modulo
    (`summarize_loop_groups`, ademas del `audit` original) -- mutar solo el
    primer literal dejaba el segundo intacto y `wiring_edges` seguia viendo la
    arista (deteccion CORRECTA del wiring real, pero MUTACION incompleta: no
    simulaba un des-cableado total). Se rompen AMBOS literales conocidos; si se
    anade un tercer call-site en el futuro, este test debe ampliarse igual."""
    guard = "check_loop_execution"
    src = (_ROOT / "scripts" / "prepush_check.py").read_text(encoding="utf-8")
    # Los 2 call-sites REALES del modulo (un `from X import Y` en una linea, y
    # un `from X import (` multilinea con el fallback try/except de cada uno).
    # Mutar solo el NOMBRE DEL MODULO (no la frase import entera) mantiene la
    # sintaxis Python VALIDA tras la mutacion -- reemplazar la frase completa
    # ("from X import (") deja el nombre importado huerfano en la linea
    # siguiente -> SyntaxError -> ast.parse() lanza -> wiring_edges() no ve
    # NINGUN guard del fichero entero, no solo este: una mutacion que rompe la
    # sintaxis no es un des-cableado, es un crash distinto (falso verde
    # medido: confirmado que con la frase entera, check_arranque_material_paths
    # tambien desaparecia del grafo).
    literal = "check_loop_execution"
    assert literal in src, (
        f"el literal del cableado {literal!r} ya no esta en prepush_check.py "
        "(test caducado: el call-site cambio de forma)"
    )
    occurrences = src.count(f"from scripts.{literal} import") + src.count(
        f"from {literal} import"
    )
    assert occurrences >= 2, (
        f"se esperaban >=2 call-sites de '{literal}' (audit + "
        "summarize_loop_groups, WOT-2026-040b + WOT-2026-055p); si cambio el "
        "numero de imports reales, actualiza este test."
    )
    # motor sintetico: solo el NOMBRE del modulo se desfigura (sintaxis intacta).
    muted = src.replace(literal, "otro_modulo_no_guard")
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "prepush_check.py").write_text(muted, encoding="utf-8")
    (tmp_path / "scripts" / "check_loop_execution.py").write_text(
        "# guard\n", encoding="utf-8"
    )
    edges = cgw.wiring_edges(tmp_path, _EMPTY_POLICY)
    assert not edges.get(guard), (
        f"des-cableado NO detectado: {guard} sigue con arista {edges.get(guard)} "
        "tras romper su import en prepush (la barrera seria falsa)."
    )


# ------------------------------------------------------------------- T-DENOM
def test_denominator_is_recursive(tmp_path):
    """rglob, no glob plano: un guard en un subdirectorio DEBE estar en el denominador
    (v3 era ciego a scripts/sandbox/check_wp_087_deliverable.py)."""
    (tmp_path / "scripts" / "sub").mkdir(parents=True)
    (tmp_path / "scripts" / "sub" / "check_nested.py").write_text(
        "# g\n", encoding="utf-8"
    )
    guards = cgw.find_guards(tmp_path)
    assert "check_nested" in guards


def test_denominator_includes_declared_no_prefix_guards(tmp_path):
    """Un guard REAL sin prefijo (pre_handoff_guard) solo entra si se DECLARA."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "pre_handoff_guard.py").write_text(
        "# g\n", encoding="utf-8"
    )
    without = cgw.find_guards(tmp_path)
    assert "pre_handoff_guard" not in without, "sin declarar no debe adivinarse"
    with_extra = cgw.find_guards(
        tmp_path, {"pre_handoff_guard": "scripts/pre_handoff_guard.py"}
    )
    assert "pre_handoff_guard" in with_extra


def test_real_denominator_sees_the_subdir_guard():
    """Contrato vivo: el denominador del repo real es RECURSIVO (rglob), no un glob
    plano de scripts/*.py. WOT-2026-024w retiro check_wp_087_deliverable (el unico
    guard en scripts/sandbox/), asi que este contrato ya no se ancla en un guard
    concreto: se verifica materializando un guard en un subdir temporal DENTRO del
    arbol de scripts/ real y comprobando que el denominador lo ve. El fixture se
    limpia; la propiedad (recursividad sobre el arbol vivo) es la que importa."""
    subdir = _ROOT / "scripts" / "sandbox"
    created_dir = not subdir.exists()
    probe = subdir / "check_recursion_probe_024w.py"
    subdir.mkdir(parents=True, exist_ok=True)
    probe.write_text("# recursion probe (WOT-2026-024w)\n", encoding="utf-8")
    try:
        guards = cgw.find_guards(_ROOT, cgw._load_policy()["extra_guards"])
        assert "check_recursion_probe_024w" in guards, (
            "denominador NO recursivo: un guard en scripts/sandbox/ no se ve"
        )
    finally:
        probe.unlink(missing_ok=True)
        if created_dir:
            subdir.rmdir()


# ----------------------------------------------------------------- T-FRONTIER
def test_frontier_includes_both_yml_and_yaml(tmp_path):
    """El glob de v3 solo veia *.yml. GitHub acepta ambos: un guard cableado en
    ci.yaml saldria falso-UNWIRED."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "a.yaml").write_text(
        "on:\n  push:\njobs:\n  j:\n    steps:\n      - run: python scripts/check_yaml.py\n",
        encoding="utf-8",
    )
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "check_yaml.py").write_text("# g\n", encoding="utf-8")
    wired, _ = cgw.audit(tmp_path, _EMPTY_POLICY)
    assert "check_yaml" in wired, "un guard en *.yaml debe verse igual que en *.yml"


def test_frontier_derives_settings_hook_targets():
    """La frontera del repo real DERIVA claude_guard_entry.py del command de
    settings.json, y encoding_post_write_hook.py del otro hook."""
    fr = {p.name for p in cgw.self_running_paths(_ROOT)}
    assert "claude_guard_entry.py" in fr
    assert "encoding_post_write_hook.py" in fr


# ------------------------------------------------------------------ T-SELFDOS
def test_printing_the_debt_does_not_wire_it(tmp_path):
    """Auto-DoS: un fichero de la frontera que IMPRIME la deuda para reportarla NO
    debe cablear a los declarados. Con KNOWN_UNWIRED en YAML (no en este .py) pasa."""
    motor = _motor(
        tmp_path,
        {
            "scripts/prepush_check.py": (
                "DEBT = {\n"
                '    "check_declared_a": "WOT-2026-024w",\n'
                '    "check_declared_b": "WOT-2026-024w",\n'
                "}\n"
                "for g, owner in DEBT.items():\n"
                "    print(f'  {g} -> {owner}')\n"
            )
        },
        guards=["check_declared_a", "check_declared_b"],
    )
    wired, _ = cgw.audit(motor, _EMPTY_POLICY)
    assert "check_declared_a" not in wired
    assert "check_declared_b" not in wired


# ---------------------------------------------------- policy format-checks (v2)
def test_bad_owner_is_rejected(tmp_path, monkeypatch):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check_new.py").write_text("# g\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n      []\n", encoding="utf-8"
    )
    policy_yaml = tmp_path / "scripts" / "guard_wiring_policy.yaml"
    policy_yaml.write_text(
        "known_unwired:\n  check_new: 'texto libre no es ticket'\n", encoding="utf-8"
    )
    monkeypatch.setattr(cgw, "POLICY_PATH", policy_yaml)
    assert cgw.main(["--motor-root", str(tmp_path)]) == 1


def test_stale_declaration_fails(tmp_path, monkeypatch):
    """Un guard DECLARADO unwired que en realidad ESTA cableado -> stale -> FALLA."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check_wired.py").write_text("# g\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n"
        "      - id: h\n        entry: python scripts/check_wired.py\n"
        "        stages: [pre-commit]\n",
        encoding="utf-8",
    )
    policy_yaml = tmp_path / "scripts" / "guard_wiring_policy.yaml"
    policy_yaml.write_text(
        "known_unwired:\n  check_wired: WOT-2026-024w\n", encoding="utf-8"
    )
    baseline_yaml = tmp_path / "baseline.yaml"
    baseline_yaml.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy_yaml)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline_yaml)
    assert cgw.main(["--motor-root", str(tmp_path)]) == 1


def test_prefix_is_not_a_substring_match(tmp_path):
    """Regresion de v1 conservada: check_backlog no casa check_backlog_commits_landed."""
    motor = _motor(
        tmp_path,
        {
            "scripts/prepush_check.py": (
                "import subprocess, sys\n"
                'subprocess.run([sys.executable, "scripts/check_backlog_long.py"])\n'
            )
        },
        guards=["check_backlog", "check_backlog_long"],
    )
    wired, unwired = cgw.audit(motor, _EMPTY_POLICY)
    assert "check_backlog_long" in wired
    assert "check_backlog" in unwired, "el prefijo no hereda el cableado del largo"


# ----------------------------------------- reuse de evidence (piloto suite-opt)
def test_audit_and_wiring_edges_reuse_passed_evidence(tmp_path):
    """Camino `evidence=ev` explicito (piloto suite-optimization): `audit` y
    `wiring_edges` deben USAR el dict ya devuelto por `collect_evidence` que se
    les pasa, no recalculalo ni sustituirlo. Una implementacion rota que ignore
    el parametro (p.ej. use {} cuando se lo pasan) deja de ver todo cableado."""
    motor = _motor(
        tmp_path,
        {
            "scripts/prepush_check.py": (
                "import subprocess, sys\n"
                'subprocess.run([sys.executable, "scripts/check_evidence_probe.py"])\n'
            )
        },
        guards=["check_evidence_probe"],
    )
    ev = cgw.collect_evidence(motor, {})
    wired, unwired = cgw.audit(motor, _EMPTY_POLICY, evidence=ev)
    assert "check_evidence_probe" in wired
    assert "check_evidence_probe" not in unwired
    edges = cgw.wiring_edges(motor, _EMPTY_POLICY, evidence=ev)
    assert edges.get("check_evidence_probe") == {"scripts/prepush_check.py"}


# ------------------------------------------- deuda HUERFANA (WOT-2026-026v)
# La declaracion acota la deuda solo mientras su dueno siga VIVO. Owner archivado
# + guard AUN sin cablear = la declaracion paso de ACOTAR la deuda a ESCONDERLA.
# El criterio es el INVARIANTE, nunca el conteo (WOT-2026-024t).
_VISTA_HEADER = (
    "# Backlog\n\n## Vista rapida\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|---|---|---|---|---|---|---|---|\n"
)


def _destino(tmp_path: Path, live_rows: str, name: str = "destino") -> Path:
    """repo_destino minimo con la cola VIVA que decide si un owner sigue vivo.

    WOT-2026-151a: la cola viva se lee por la tabla '## Vista rapida' (celda
    propia de cada fila de 8 celdas), no raspando menciones: `live_rows` son
    filas de esa tabla y aqui se les antepone la cabecera real.
    """
    dest = tmp_path / name
    (dest / ".agent" / "collaboration").mkdir(parents=True, exist_ok=True)
    (dest / ".agent" / "collaboration" / "backlog.md").write_text(
        _VISTA_HEADER + live_rows, encoding="utf-8"
    )
    return dest


@pytest.mark.parametrize(
    "owner, live_rows, expected",
    [
        # el fallo que este ticket cierra: dueno archivado, guard sin cablear
        ("WOT-2026-023t", "| Alta | WOT-2026-019o | otra cosa viva |\n", ["check_new"]),
        # con el dueno VIVO NO dispara: es deuda declarada y acotada, no huerfana
        ("WOT-2026-023t", "| Alta | WOT-2026-023t | sigue en cola |\n", []),
        # BY-DESIGN no tiene dueno que archivar -> nunca es huerfana
        ("BY-DESIGN: circular por diseno", "| Alta | WOT-2026-019o | x |\n", []),
    ],
    ids=["owner-archivado-dispara", "owner-vivo-no-dispara", "by-design-exento"],
)
def test_orphan_owner_invariant(owner, live_rows, expected):
    known = {"check_new": owner}
    got = cgw._orphan_owners(
        known, ["check_new"], set(cgw._TICKET_ANYWHERE.findall(live_rows))
    )
    assert [g.split(" -> ")[0] for g in got] == expected


def test_orphan_owner_ignores_guards_that_got_wired(tmp_path):
    """Un guard con owner archivado que YA esta cableado no es huerfano: es `stale`.

    Sin este limite el gate reportaria dos veces el mismo hecho con dos remedios
    contradictorios ("reabre el ticket" vs "borra la declaracion").
    """
    known = {"check_new": "WOT-2026-023t"}
    # La policy entera puede entrar al cruce, pero stale se excluye para no
    # duplicar el error especifico de declaracion stale.
    assert cgw._orphan_owners(known, ["check_new"], set(), {"check_new"}) == []


def test_orphan_owner_fails_only_under_strict(tmp_path, monkeypatch):
    """Mutation-verify de EXTREMO A EXTREMO por el CLI real (no por la funcion pura).

    Mismo arbol, mismo destino: normal -> exit 0 (WARN nombrado);
    `--strict` -> exit 1. El par de exit codes ES la barrera.
    """
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check_new.py").write_text("# g\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n      []\n", encoding="utf-8"
    )
    policy_yaml = tmp_path / "scripts" / "guard_wiring_policy.yaml"
    policy_yaml.write_text(
        "known_unwired:\n  check_new: WOT-2026-023t\n", encoding="utf-8"
    )
    baseline_yaml = tmp_path / "baseline.yaml"
    baseline_yaml.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy_yaml)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline_yaml)
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    dest = _destino(
        tmp_path,
        "| Alta | WOT-2026-019o | el dueno NO esta aqui | s | pending | - | t | - |\n",
    )
    argv = ["--motor-root", str(tmp_path), "--project-root", str(dest)]

    assert cgw.main(argv) == 0, (
        "en modo normal la huerfana es WARN, no rompe pre-commit"
    )
    assert cgw.main([*argv, "--strict"]) == 1, "en --strict la huerfana FALLA"


def test_orphan_check_skips_explicitly_without_destino(tmp_path, monkeypatch, capsys):
    """Sin destino resoluble: SKIP IMPRESO y exit 0 -- nunca crash, nunca silencio.

    Es la forma EXACTA del call-site real (`.pre-commit-config.yaml`, que no pasa
    ninguna de las dos flags). Un guard del motor que reviente en un destino sin
    backlog es peor que la deuda que cierra.
    """
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check_new.py").write_text("# g\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n      []\n", encoding="utf-8"
    )
    policy_yaml = tmp_path / "scripts" / "guard_wiring_policy.yaml"
    policy_yaml.write_text(
        "known_unwired:\n  check_new: WOT-2026-023t\n", encoding="utf-8"
    )
    baseline_yaml = tmp_path / "baseline.yaml"
    baseline_yaml.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy_yaml)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline_yaml)
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)

    # SIN --strict a proposito: `--strict` falla por la deuda DECLARADA (regla
    # preexistente) y ese 1 enmascararia el veredicto que aqui se mide.
    assert cgw.main(["--motor-root", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    # WOT-2026-070k: el SKIP ya no es silencioso -- va a STDERR con la
    # instruccion de pasar --project-root; stdout queda limpio.
    assert "SKIP orphan-owner check" in captured.err, (
        "el skip es LOUD en stderr (070k), no se calla ni se mezcla con stdout"
    )
    assert "HUERFANA" not in captured.out, (
        "sin destino no se puede afirmar que un owner murio"
    )


def test_orphan_check_skips_when_destino_has_no_backlog(tmp_path, monkeypatch, capsys):
    """Destino RESUELTO pero sin backlog.md -> SKIP, no un mar de falsos huerfanos.

    Sin este limite un destino recien instalado veria TODA la deuda declarada
    reportada como huerfana: el backlog vacio no dice 'todos archivados'.
    """
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check_new.py").write_text("# g\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n      []\n", encoding="utf-8"
    )
    policy_yaml = tmp_path / "scripts" / "guard_wiring_policy.yaml"
    policy_yaml.write_text(
        "known_unwired:\n  check_new: WOT-2026-023t\n", encoding="utf-8"
    )
    baseline_yaml = tmp_path / "baseline.yaml"
    baseline_yaml.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy_yaml)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline_yaml)
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    empty = tmp_path / "sin_backlog"
    empty.mkdir()

    assert cgw.main(["--motor-root", str(tmp_path), "--project-root", str(empty)]) == 0
    out = capsys.readouterr().out
    assert "SKIP orphan-owner check" in out
    assert "HUERFANA" not in out, "backlog ausente != 'todos los owners archivados'"


def _orphan_motor(tmp_path, monkeypatch, owner, *, with_guard_file=True):
    """Motor minimo con UN guard sin cablear (`check_new`) y deuda declarada."""
    (tmp_path / "scripts").mkdir(exist_ok=True)
    if with_guard_file:
        (tmp_path / "scripts" / "check_new.py").write_text("# g\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n      []\n", encoding="utf-8"
    )
    policy_yaml = tmp_path / "scripts" / "guard_wiring_policy.yaml"
    policy_yaml.write_text(
        f"known_unwired:\n  check_new: {owner!r}\n", encoding="utf-8"
    )
    baseline_yaml = tmp_path / "baseline.yaml"
    baseline_yaml.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy_yaml)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline_yaml)
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)


_VIVA = "| Alta | WOT-2026-111a | fila viva | s | pending | - | t | - |\n"
_VIVA_CITA = (
    "| Alta | WOT-2026-111a | cita a WOT-2026-999z | s | pending | WOT-2026-999z "
    "| t | - |\n"
)


def test_live_owner_counts_own_row_not_prose_mention(tmp_path):
    """WOT-2026-151a (a)(b): vivo = celda PROPIA de la tabla, no una mencion en prosa."""
    dest = _destino(tmp_path, _VIVA_CITA)
    live, err = cgw._live_owner_tickets(dest)
    assert err is None
    assert live == {"WOT-2026-111a"}, "un ID solo citado en prosa NO es una fila viva"


def test_orphan_by_prose_only_owner_warns_then_fails_strict(
    tmp_path, monkeypatch, capsys
):
    """(a) E2E por el CLI: dueno archivado que una fila viva cita -> huerfano.

    Normal -> WARN nombrado y rc 0; `--strict` -> rc 1.
    """
    _orphan_motor(tmp_path, monkeypatch, "WOT-2026-999z")
    dest = _destino(tmp_path, _VIVA_CITA)
    argv = ["--motor-root", str(tmp_path), "--project-root", str(dest)]
    assert cgw.main(argv) == 0
    out = capsys.readouterr().out
    assert "HUERFANA" in out and "check_new -> WOT-2026-999z" in out
    assert cgw.main([*argv, "--strict"]) == 1


def test_owner_with_own_live_row_is_not_orphan(tmp_path, monkeypatch, capsys):
    """(b) el dueno con fila propia en la tabla no sale huerfano."""
    _orphan_motor(tmp_path, monkeypatch, "WOT-2026-111a")
    dest = _destino(tmp_path, _VIVA_CITA)
    assert cgw.main(["--motor-root", str(tmp_path), "--project-root", str(dest)]) == 0
    assert "HUERFANA" not in capsys.readouterr().out


def test_ticket_owned_entry_without_findable_guard_is_judged(
    tmp_path, monkeypatch, capsys
):
    """WOT-2026-152p: la policy entera tambien cruza guards residentes en destino."""
    _orphan_motor(tmp_path, monkeypatch, "WOT-2026-999z", with_guard_file=False)
    dest = _destino(tmp_path, _VIVA_CITA)
    argv = ["--motor-root", str(tmp_path), "--project-root", str(dest)]
    assert cgw.main(argv) == 0
    out = capsys.readouterr().out
    assert "HUERFANA" in out and "check_new -> WOT-2026-999z" in out
    assert cgw.main([*argv, "--strict"]) == 1


def test_destination_resident_entry_with_live_owner_passes(
    tmp_path, monkeypatch, capsys
):
    """A destination-resident guard with a proper live owner is accepted."""
    _orphan_motor(tmp_path, monkeypatch, "WOT-2026-111a", with_guard_file=False)
    dest = _destino(tmp_path, _VIVA)
    assert cgw.main(["--motor-root", str(tmp_path), "--project-root", str(dest)]) == 0
    assert "HUERFANA" not in capsys.readouterr().out


def test_destination_resident_by_design_entry_passes(tmp_path, monkeypatch, capsys):
    """A destination-resident BY-DESIGN entry is not an orphan."""
    _orphan_motor(
        tmp_path,
        monkeypatch,
        "BY-DESIGN: vive en un repo destino separado con cableado propio",
        with_guard_file=False,
    )
    dest = _destino(tmp_path, _VIVA_CITA)
    assert cgw.main(["--motor-root", str(tmp_path), "--project-root", str(dest)]) == 0
    assert "HUERFANA" not in capsys.readouterr().out


def test_live_owner_without_vista_rapida_skips(tmp_path):
    """Backlog sin tabla 'Vista rapida' -> SKIP nombrado, no 'todos archivados'."""
    dest = tmp_path / "d"
    (dest / ".agent" / "collaboration").mkdir(parents=True)
    (dest / ".agent" / "collaboration" / "backlog.md").write_text(
        "| Alta | WOT-2026-111a | sin cabecera |\n", encoding="utf-8"
    )
    live, err = cgw._live_owner_tickets(dest)
    assert live is None and "Vista rapida" in err


def test_live_owner_row_with_extra_cell_is_dropped_known_limit(tmp_path):
    """LIMITE DECLARADO: una fila con 9 celdas (un '|' dentro de una celda) no es
    una fila bien formada y su ID NO cuenta como vivo (WARN huerfano, nunca
    bloqueante; el contrato de backlog rechaza esa fila por otro lado)."""
    fila9 = "| Alta | WOT-2026-111a | a | b | c | d | e | f | g |\n"
    dest = _destino(tmp_path, _VIVA.replace("111a", "222b") + fila9)
    live, err = cgw._live_owner_tickets(dest)
    assert err is None and live == {"WOT-2026-222b"}


def test_ticket_anywhere_matches_the_owner_grammar():
    """Los dos regex son gemelos deliberados; si divergen, un owner VIVO se
    reportaria huerfano en falso por no casar con su propia fila del backlog."""
    owner = "WOT-2026-023t"
    assert cgw._TICKET.match(owner)
    assert cgw._TICKET_ANYWHERE.findall(f"| Alta | {owner} | prosa alrededor |") == [
        owner
    ]


# ------------------------------------- cutoff de cableado (WOT-2026-042i)
# "Declarar deuda" dejaba de caducar: un guard con dueno-ticket pasaba para
# siempre con solo WARN. Un guard NUEVO (nacido DESPUES del corte) que llegue
# sin cablear y sin BY-DESIGN debe BLOQUEAR siempre, sin necesitar --strict;
# la deuda HISTORICA (nacida on/before el corte) sigue grandfathered.
#
# `_guard_birth_date` se mockea (dependency injection, no un repo git
# sintetico): un test que dependiera del historial real de ESTE repo se
# romperia con cada rebase/squash (leccion ya medida, ver prompt de despacho).
def _cutoff_motor(tmp_path: Path, owner: str) -> Path:
    motor = _motor(
        tmp_path,
        {},  # sin prepush/pre-commit: el guard nunca se cablea
        guards=["check_new"],
    )
    policy_yaml = motor / "scripts" / "guard_wiring_policy.yaml"
    policy_yaml.write_text(
        f"known_unwired:\n  check_new: {owner!r}\n", encoding="utf-8"
    )
    baseline_yaml = motor / "baseline.yaml"
    baseline_yaml.write_text("wired_baseline: {}\n", encoding="utf-8")
    return motor


def test_new_debt_after_cutoff_blocks_without_strict(tmp_path, monkeypatch):
    motor = _cutoff_motor(tmp_path, "WOT-2026-999z")
    monkeypatch.setattr(
        cgw, "POLICY_PATH", motor / "scripts" / "guard_wiring_policy.yaml"
    )
    monkeypatch.setattr(cgw, "BASELINE_PATH", motor / "baseline.yaml")
    monkeypatch.setattr(
        cgw,
        "_guard_birth_date",
        lambda path: cgw._WIRING_CUTOFF_DATE + datetime.timedelta(days=1),
    )
    assert cgw.main(["--motor-root", str(motor)]) == 1, (
        "un guard nacido DESPUES del corte, declarado como deuda ticket-owned "
        "(no BY-DESIGN), debe bloquear SIN --strict"
    )


def test_old_debt_on_or_before_cutoff_only_blocks_under_strict(tmp_path, monkeypatch):
    motor = _cutoff_motor(tmp_path, "WOT-2026-999z")
    monkeypatch.setattr(
        cgw, "POLICY_PATH", motor / "scripts" / "guard_wiring_policy.yaml"
    )
    monkeypatch.setattr(cgw, "BASELINE_PATH", motor / "baseline.yaml")
    monkeypatch.setattr(cgw, "_guard_birth_date", lambda path: cgw._WIRING_CUTOFF_DATE)
    assert cgw.main(["--motor-root", str(motor)]) == 0, (
        "deuda nacida EN o ANTES del corte sigue grandfathered -- comportamiento "
        "historico sin cambios"
    )
    assert cgw.main(["--motor-root", str(motor), "--strict"]) == 1, (
        "--strict sigue fallando sobre deuda grandfathered, igual que antes de este ticket"
    )


def test_by_design_never_blocks_regardless_of_birth_date(tmp_path, monkeypatch):
    motor = _cutoff_motor(tmp_path, "BY-DESIGN: circular por diseno")
    monkeypatch.setattr(
        cgw, "POLICY_PATH", motor / "scripts" / "guard_wiring_policy.yaml"
    )
    monkeypatch.setattr(cgw, "BASELINE_PATH", motor / "baseline.yaml")
    monkeypatch.setattr(
        cgw,
        "_guard_birth_date",
        lambda path: cgw._WIRING_CUTOFF_DATE + datetime.timedelta(days=365),
    )
    assert cgw.main(["--motor-root", str(motor)]) == 0, (
        "BY-DESIGN es permanente: ni siquiera un guard recien nacido bloquea con "
        "una razon BY-DESIGN valida"
    )
    assert cgw.main(["--motor-root", str(motor), "--strict"]) == 0, (
        "--strict tampoco falla sobre BY-DESIGN -- nunca fue deuda"
    )


def test_unknown_birth_date_fails_open_as_grandfathered(tmp_path, monkeypatch):
    """git ausente/fallido -> `_guard_birth_date` devuelve None -- fail-open, NUNCA
    bloquea por un corte que no se pudo determinar (mismo principio que el resto
    del modulo ante ausencia de git, ver `_tracked`)."""
    motor = _cutoff_motor(tmp_path, "WOT-2026-999z")
    monkeypatch.setattr(
        cgw, "POLICY_PATH", motor / "scripts" / "guard_wiring_policy.yaml"
    )
    monkeypatch.setattr(cgw, "BASELINE_PATH", motor / "baseline.yaml")
    monkeypatch.setattr(cgw, "_guard_birth_date", lambda path: None)
    assert cgw.main(["--motor-root", str(motor)]) == 0


def test_guard_birth_date_reads_real_git_history(tmp_path):
    """Control positivo (no mockeado): un repo git sintetico real, UN commit que
    anade el guard en una fecha fija -- `_guard_birth_date` debe leer ESA fecha
    del historial real, no inventarla."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    guard_path = repo / "scripts" / "check_new.py"
    guard_path.write_text("# g\n", encoding="utf-8")
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "GIT_AUTHOR_DATE": "2026-01-15T00:00:00",
        "GIT_COMMITTER_DATE": "2026-01-15T00:00:00",
    }

    full_env = {**os.environ, **env}
    subprocess.run([cgw._git(), "init", "-q"], cwd=repo, check=True)
    subprocess.run([cgw._git(), "add", "scripts/check_new.py"], cwd=repo, check=True)
    subprocess.run(
        [cgw._git(), "commit", "-q", "-m", "add guard"],
        cwd=repo,
        check=True,
        env=full_env,
    )
    assert cgw._guard_birth_date(guard_path) == datetime.date(2026, 1, 15)


def test_guard_birth_date_returns_none_for_untracked_file(tmp_path):
    """Fichero que existe en disco pero nunca se trackeo -- `git log` no devuelve
    nada -> None, nunca una excepcion ni una fecha inventada."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    guard_path = repo / "scripts" / "check_untracked.py"
    guard_path.write_text("# g\n", encoding="utf-8")
    subprocess.run([cgw._git(), "init", "-q"], cwd=repo, check=True)
    assert cgw._guard_birth_date(guard_path) is None


# ------------------------------------------------------- WOT-2026-143a: recibo de integracion
# `scripts/flight/integrate_ticket.py` NO lleva prefijo check_/validate_/guard_ (GUARD_PREFIXES),
# asi que no esta en el denominador de `find_guards` y no entra en EXPECTED_WIRED_REAL; declararlo
# exigiria `scripts/guard_wiring_policy.yaml::extra_guards` (fuera del alcance de 143a). Su
# cableado es el paso de cierre `integration_receipts` invocado desde `run_closeout`, y lo fijan
# estos dos tests (AST del fuente real + su des-cableado en una copia).
_CLOSEOUT_STEP = "_step_integration_receipts"


def _names_called_in(src: str, func: str) -> set[str]:
    """Nombres invocados (`f(...)`) dentro de la funcion de nivel superior `func`."""
    import ast

    for node in ast.parse(src).body:
        if isinstance(node, ast.FunctionDef) and node.name == func:
            return {
                c.func.id
                for c in ast.walk(node)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
            }
    raise AssertionError(f"{func} ya no existe en el fuente analizado")


def test_integration_receipts_step_is_wired_from_run_closeout():
    """POSITIVO en el repo real: `run_closeout` invoca el paso, el paso delega en
    `gates.step_integration_receipts`, y ese lee los recibos del wrapper. Si alguien retira
    la llamada, saltarse el wrapper deja de cazarse en el cierre (la barrera es por AUSENCIA)."""
    closeout = (_ROOT / "scripts" / "session_closeout.py").read_text(encoding="utf-8")
    assert _CLOSEOUT_STEP in _names_called_in(closeout, "run_closeout")
    assert "_step_integration_receipts_impl" in _names_called_in(
        closeout, _CLOSEOUT_STEP
    )
    gates_src = (_ROOT / "scripts" / "closeout_steps" / "gates.py").read_text(
        encoding="utf-8"
    )
    assert "verify_receipts" in _names_called_in(gates_src, "step_integration_receipts")
    assert (_ROOT / "scripts" / "flight" / "integrate_ticket.py").is_file()


def test_integration_receipts_dewiring_is_caught():
    """MUTATION M2, EJECUTADA sobre una COPIA del fuente (nunca el arbol real): retirar la
    llamada del paso en `run_closeout` -> el detector AST deja de verla."""
    closeout = (_ROOT / "scripts" / "session_closeout.py").read_text(encoding="utf-8")
    call = f"{_CLOSEOUT_STEP}(project_root, dry_run)"
    assert call in closeout, "la llamada cambio de forma: actualiza este test"
    assert _CLOSEOUT_STEP in _names_called_in(closeout, "run_closeout")  # control +
    muted = closeout.replace(call, "(project_root, dry_run)")
    assert _CLOSEOUT_STEP not in _names_called_in(muted, "run_closeout")


_SOURCE_104Y = """import subprocess
import scripts.check_imp


def first():
    def inner():
        subprocess.run(["python", "scripts/check_deep.py"])

    subprocess.run(["python", "scripts/check_a.py"])
    inner()


def twice():
    subprocess.run(["python", "scripts/check_old.py"])


def last(cmd):
    subprocess.run(cmd)
    subprocess.run(["python", "scripts/check_b.py", "scripts/check_a.py"])


def twice():
    first()
    subprocess.run("python scripts/check_new.py")


last("scripts/check_c.py")
from scripts import check_d
from scripts.check_e import main
"""


def test_104y_y02_python_invocations_preserves_exact_order_and_repetitions() -> None:
    """y-02: the optimized walk preserves the measured evidence list exactly."""
    assert cgw._python_invocations(_SOURCE_104Y) == [
        ("check_imp.py", 2),
        ("check_e.py", 29),
        ("check_c.py", 27),
        ("check_a.py", 9),
        ("check_old.py", 14),
        ("check_b.py", 19),
        ("check_a.py", 19),
        ("check_new.py", 24),
        ("check_deep.py", 7),
        ("check_a.py", 9),
        ("check_deep.py", 7),
        ("check_new.py", 24),
        ("check_b.py", 19),
        ("check_a.py", 19),
        ("check_deep.py", 7),
    ]


def test_104y_y03_ast_walks_are_bounded_per_scope(monkeypatch) -> None:
    """y-03: the module is walked twice at most and each retained function once."""
    original = cgw.ast.walk
    roots = []

    def spy(node):
        if isinstance(
            node, (cgw.ast.Module, cgw.ast.FunctionDef, cgw.ast.AsyncFunctionDef)
        ):
            roots.append(node)
        return original(node)

    monkeypatch.setattr(cgw.ast, "walk", spy)
    cgw._python_invocations(_SOURCE_104Y)

    module_roots = [node for node in roots if isinstance(node, cgw.ast.Module)]
    function_roots = [
        node
        for node in roots
        if isinstance(node, (cgw.ast.FunctionDef, cgw.ast.AsyncFunctionDef))
    ]
    assert len(module_roots) <= 2
    assert function_roots
    assert len(function_roots) == len(set(map(id, function_roots)))


def test_104y_y04a_same_function_name_in_sequential_sources() -> None:
    """y-04a: two sequential sources with the same function name stay isolated."""
    first = 'import subprocess\n\ndef launch():\n    subprocess.run("python scripts/check_old.py")\n\nlaunch()\n'
    second = 'import subprocess\n\ndef launch():\n    subprocess.run("python scripts/check_new.py")\n\nlaunch()\n'

    assert cgw._python_invocations(first) == [("check_old.py", 4), ("check_old.py", 4)]
    assert cgw._python_invocations(second) == [("check_new.py", 4), ("check_new.py", 4)]


def test_104y_y04b_execution_state_is_recomputed_and_exception_safe(
    tmp_path: Path, monkeypatch
) -> None:
    """y-04b: token and AST state is per execution and survives a failed run cleanly."""
    first_text = "python scripts/check_state.py"
    second_text = "python scripts/check_other.py"
    source = (
        "import subprocess\n"
        f'subprocess.run("{first_text}")\n'
        f'subprocess.run("{second_text}")\n'
    )
    target = (
        _motor(tmp_path, {"scripts/prepush_check.py": source})
        / "scripts"
        / "prepush_check.py"
    )
    monkeypatch.setattr(cgw, "self_running_paths", lambda _root: [target])
    before = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes()
        for p in tmp_path.rglob("*")
        if p.is_file()
    }
    original = cgw._command_tokens
    seen: list[str] = []

    def spy(text, depth=0):
        seen.append(text)
        return original(text, depth)

    monkeypatch.setattr(cgw, "_command_tokens", spy)
    clean_collect = cgw.collect_evidence(tmp_path, _EMPTY_POLICY["extra_guards"])
    clean_collect_texts = list(seen)
    assert clean_collect_texts == [first_text, second_text]
    assert cgw._SINK_ARG_TOKEN_CACHE.get() is None

    failure_seen: list[str] = []
    failed = {"value": False}

    def fail_second(text, depth=0):
        failure_seen.append(text)
        if text == second_text and not failed["value"]:
            failed["value"] = True
            raise RuntimeError("synthetic token failure")
        return original(text, depth)

    monkeypatch.setattr(cgw, "_command_tokens", fail_second)
    with pytest.raises(RuntimeError, match="synthetic token failure"):
        cgw.collect_evidence(tmp_path, _EMPTY_POLICY["extra_guards"])
    assert failure_seen == clean_collect_texts
    assert cgw._SINK_ARG_TOKEN_CACHE.get() is None

    seen.clear()
    monkeypatch.setattr(cgw, "_command_tokens", spy)
    retry_collect = cgw.collect_evidence(tmp_path, _EMPTY_POLICY["extra_guards"])
    assert retry_collect == clean_collect
    assert seen == clean_collect_texts
    assert cgw._SINK_ARG_TOKEN_CACHE.get() is None

    seen.clear()
    monkeypatch.setattr(cgw, "_command_tokens", spy)
    clean_direct = cgw._python_invocations(source)
    clean_direct_texts = list(seen)
    assert clean_direct_texts == [first_text, second_text]
    assert cgw._SINK_ARG_TOKEN_CACHE.get() is None

    direct_failure_seen: list[str] = []
    direct_failed = {"value": False}

    def fail_second_direct(text, depth=0):
        direct_failure_seen.append(text)
        if text == second_text and not direct_failed["value"]:
            direct_failed["value"] = True
            raise RuntimeError("synthetic token failure")
        return original(text, depth)

    monkeypatch.setattr(cgw, "_command_tokens", fail_second_direct)
    with pytest.raises(RuntimeError, match="synthetic token failure"):
        cgw._python_invocations(source)
    assert direct_failure_seen == clean_direct_texts
    assert cgw._SINK_ARG_TOKEN_CACHE.get() is None

    seen.clear()
    monkeypatch.setattr(cgw, "_command_tokens", spy)
    retry_direct = cgw._python_invocations(source)
    assert retry_direct == clean_direct
    assert seen == clean_direct_texts
    assert cgw._SINK_ARG_TOKEN_CACHE.get() is None

    after = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes()
        for p in tmp_path.rglob("*")
        if p.is_file()
    }
    assert before == after


def test_104y_y05_dead_branches_do_not_emit_evidence() -> None:
    """y-05: calls inside literal false branches are pruned before indexing."""
    source = """import subprocess
if False:
    subprocess.run(["python", "scripts/check_dead.py"])


def launch():
    if False:
        subprocess.run(["python", "scripts/check_dead.py"])


launch()
"""
    assert cgw._python_invocations(source) == []


def test_104y_y06_injected_callable_parameter_is_detected() -> None:
    """y-06: an injected callable parameter remains an executable sink."""
    source = 'def launch(cb):\n    cb(["python", "scripts/check_inj.py"])\n'

    assert cgw._python_invocations(source) == [("check_inj.py", 2)]


def test_104y_y07_repeated_text_is_tokenized_once_across_frontier_files(
    tmp_path: Path, monkeypatch
) -> None:
    """y-07: one token calculation serves repetitions across both frontier files."""
    source = 'import subprocess\nsubprocess.run("python scripts/check_rep.py")\nsubprocess.run("python scripts/check_rep.py")\n'
    root = _motor(
        tmp_path,
        {
            "scripts/prepush_check.py": source,
            "scripts/session_closeout.py": source,
        },
    )
    paths = [
        root / "scripts" / "prepush_check.py",
        root / "scripts" / "session_closeout.py",
    ]
    monkeypatch.setattr(cgw, "self_running_paths", lambda _root: paths)
    original = cgw._command_tokens
    calls = []

    def spy(text, depth=0):
        if text == "python scripts/check_rep.py":
            calls.append(text)
        return original(text, depth)

    monkeypatch.setattr(cgw, "_command_tokens", spy)
    evidence = cgw.collect_evidence(root, _EMPTY_POLICY["extra_guards"])

    assert calls == ["python scripts/check_rep.py"]
    assert evidence["check_rep"] == [
        ("scripts/prepush_check.py", 2),
        ("scripts/prepush_check.py", 3),
        ("scripts/session_closeout.py", 2),
        ("scripts/session_closeout.py", 3),
    ]


def test_104y_y07b_reentry_reuses_outer_text_cache(tmp_path: Path, monkeypatch) -> None:
    """y-07b: nested python-c execution does not discard the outer cache."""
    source = """import subprocess
subprocess.run("python scripts/check_rep.py")
subprocess.run("python -c 'import scripts.check_pay'")
subprocess.run("python scripts/check_rep.py")
"""
    original = cgw._command_tokens
    calls: list[str] = []

    def spy(text, depth=0):
        if text == "python scripts/check_rep.py":
            calls.append(text)
        return original(text, depth)

    monkeypatch.setattr(cgw, "_command_tokens", spy)
    evidence = cgw._python_invocations(source)

    assert calls == ["python scripts/check_rep.py"]
    assert evidence == [
        ("check_rep.py", 2),
        ("check_pay.py", 3),
        ("check_rep.py", 4),
    ]

    calls.clear()
    root = _motor(tmp_path, {"scripts/prepush_check.py": source})
    target = root / "scripts" / "prepush_check.py"
    monkeypatch.setattr(cgw, "self_running_paths", lambda _root: [target])
    monkeypatch.setattr(cgw, "_command_tokens", spy)
    collected = cgw.collect_evidence(root, _EMPTY_POLICY["extra_guards"])

    assert calls == ["python scripts/check_rep.py"]
    assert collected == {
        "check_pay": [("scripts/prepush_check.py", 3)],
        "check_rep": [
            ("scripts/prepush_check.py", 2),
            ("scripts/prepush_check.py", 4),
        ],
    }


def _049l_anchor(text):
    """Before: receive one anchor literal.
    During: surround it with backtick delimiters.
    After: return the Ancla fragment.
    """
    return f"Ancla: {chr(96)}{text}{chr(96)}"


def _049l_run(tmp_path, monkeypatch, capsys, files, wired_via):
    """Before: receive toy files and wired-via declarations.
    During: write motor, JSON-YAML policy, and empty baseline, then invoke main.
    After: return rc and stdout without a traceback.
    """
    motor = tmp_path / "motor"
    motor.mkdir(exist_ok=True)
    for rel, body in files.items():
        path = motor / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode("utf-8") if isinstance(body, str) else body)
    policy = motor / "scripts" / "guard_wiring_policy.yaml"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_bytes(
        json.dumps({"wired_via": wired_via}, ensure_ascii=False).encode("utf-8")
    )
    baseline = motor / "baseline.yaml"
    baseline.write_bytes(b"wired_baseline: {}\n")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline)
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    rc = cgw.main(["--motor-root", str(motor)])
    output = capsys.readouterr().out
    assert "Traceback" not in output
    return rc, output


def _049l_red_green(
    tmp_path, monkeypatch, capsys, files, name, bad, cause, good, good_files=None
):
    """Before: receive one bad citation and a healthy control.
    During: execute both through main.
    After: the bad cause is exact and the control has no diagnostics.
    """
    rc, output = _049l_run(tmp_path, monkeypatch, capsys, files, {name: bad})
    assert rc == 1
    assert f"[guard-wiring] ERROR: {name}: {cause}" in output
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        good_files or {"scripts/source.py": "value = needle\n"},
        {name: good},
    )
    assert rc == 0 and "ERROR" not in output and "AVISO" not in output


@pytest.mark.parametrize(
    "name, citation, cause",
    [
        ("missing", "scripts/nope.py:1", "el fichero no existe o no es un fichero"),
        ("parent", "../fuera.py:1", "la ruta queda fuera de la raiz del motor"),
        ("absolute", "ABSOLUTE:1", "la ruta es absoluta o lleva unidad"),
        (
            "drive_relative",
            "C:scripts/source.py:1",
            "la ruta es absoluta o lleva unidad",
        ),
        ("rooted", "/scripts/source.py:1", "la ruta es absoluta o lleva unidad"),
    ],
)
def test_049l_w01_paths_are_rejected_without_reading_outside(
    tmp_path, monkeypatch, capsys, name, citation, cause
):
    """Before: exercise five path forms.
    During: reject outside paths before read/is_file.
    After: each red case has its healthy control.
    """
    outside = tmp_path / "fuera.py"
    outside.write_bytes(b"value = needle\n")
    reads = []
    old_read, old_file = Path.read_text, Path.is_file

    def read_spy(path, *args, **kwargs):
        if path == outside:
            reads.append("read")
        return old_read(path, *args, **kwargs)

    def file_spy(path, *args, **kwargs):
        if path == outside:
            reads.append("is_file")
        return old_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_spy)
    monkeypatch.setattr(Path, "is_file", file_spy)
    if name == "absolute":
        citation = f"{outside}:1"
    bad = f"{citation} {_049l_anchor('value = needle')}"
    good = f"scripts/source.py:1 {_049l_anchor('value = needle')}"
    _049l_red_green(
        tmp_path,
        monkeypatch,
        capsys,
        {"scripts/source.py": "value = needle\n"},
        name,
        bad,
        cause,
        good,
    )
    if name in {"parent", "absolute"}:
        assert reads == []


@pytest.mark.parametrize(
    "name, path, source, citation, anchor, expected",
    [
        (
            "too_far",
            "scripts/source.py",
            "uno = 1\nneedle = 2\ntres = 3\n",
            "scripts/source.py:1-4",
            "needle",
            "[guard-wiring] ERROR: too_far: rango imposible 1-4 (lineas: 3)",
        ),
        (
            "zero",
            "scripts/source.py",
            "uno = 1\nneedle = 2\ntres = 3\n",
            "scripts/source.py:0",
            "needle",
            "[guard-wiring] ERROR: zero: rango imposible 0-0 (lineas: 3)",
        ),
        (
            "reverse",
            "scripts/source.py",
            "uno = 1\nneedle = 2\ntres = 3\n",
            "scripts/source.py:3-2",
            "needle",
            "[guard-wiring] ERROR: reverse: rango imposible 3-2 (lineas: 3)",
        ),
    ],
)
def test_049l_w02_impossible_ranges(
    tmp_path, monkeypatch, capsys, name, path, source, citation, anchor, expected
):
    """Before: receive one impossible range case.
    During: run the cited anchor against the three-line source.
    After: emit the exact range diagnostic and accept the healthy range.
    """
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: source},
        {name: f"{citation} {_049l_anchor(anchor)}"},
    )
    assert rc == 1
    assert expected in output.splitlines()
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: source},
        {name: f"scripts/source.py:1-3 {_049l_anchor('needle')}"},
    )
    assert rc == 0 and "ERROR" not in output and "AVISO" not in output


@pytest.mark.parametrize(
    "name, path, source, citation, anchor, expected, control_body, control_anchor",
    [
        (
            "absent",
            "scripts/source.py",
            "value = 1\n",
            "scripts/source.py:1",
            "needle",
            "[guard-wiring] ERROR: absent: el ancla no esta en ninguna linea de codigo",
            "value = needle\n",
            "value = needle",
        ),
        (
            "comment",
            "scripts/source.py",
            "# needle\nvalue = 1\n",
            "scripts/source.py:1",
            "needle",
            "[guard-wiring] ERROR: comment: el ancla no esta en ninguna linea de codigo",
            "value = needle\n",
            "value = needle",
        ),
        (
            "trailing_comment",
            "scripts/source.py",
            "value = 1  # needle\n",
            "scripts/source.py:1",
            "needle",
            "[guard-wiring] ERROR: trailing_comment: el ancla no esta en ninguna linea de codigo",
            "value = needle\n",
            "value = needle",
        ),
        (
            "module_docstring",
            "scripts/source.py",
            '"""needle"""\nvalue = 1\n',
            "scripts/source.py:1",
            "needle",
            "[guard-wiring] ERROR: module_docstring: el ancla no esta en ninguna linea de codigo",
            "value = needle\n",
            "value = needle",
        ),
        (
            "function_docstring",
            "scripts/source.py",
            'def f():\n    """needle"""\n    return 1\n',
            "scripts/source.py:2",
            "needle",
            "[guard-wiring] ERROR: function_docstring: el ancla no esta en ninguna linea de codigo",
            "value = needle\n",
            "value = needle",
        ),
        (
            "body_string",
            "scripts/source.py",
            'def f():\n    x = 1\n    """needle"""\n    return x\n',
            "scripts/source.py:3",
            "needle",
            "[guard-wiring] ERROR: body_string: el ancla no esta en ninguna linea de codigo",
            "value = needle\n",
            "value = needle",
        ),
        (
            "ps1_comment",
            "scripts/source.ps1",
            "# needle\nWrite-Host ok\n",
            "scripts/source.ps1:1",
            "needle",
            "[guard-wiring] ERROR: ps1_comment: el ancla no esta en ninguna linea de codigo",
            "Write-Host needle\n",
            "needle",
        ),
        (
            "docstring_glue",
            "scripts/source.py",
            'x = 1; """doc"""; y = 2\n',
            "scripts/source.py:1",
            "x = 1;          ; y = 2",
            "[guard-wiring] ERROR: docstring_glue: el ancla no esta en ninguna linea de codigo",
            "value = needle\n",
            "value = needle",
        ),
    ],
)
def test_049l_w03_anchor_must_be_code(
    tmp_path,
    monkeypatch,
    capsys,
    name,
    path,
    source,
    citation,
    anchor,
    expected,
    control_body,
    control_anchor,
):
    """Before: receive one non-code anchor case.
    During: run it and then its executable control through the guard.
    After: the exact error line is present and the control is clean.
    """
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: source},
        {name: f"{citation} {_049l_anchor(anchor)}"},
    )
    assert rc == 1
    assert expected in output.splitlines()
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: control_body},
        {name: f"{path}:1 {_049l_anchor(control_anchor)}"},
    )
    assert rc == 0 and "ERROR" not in output and "AVISO" not in output


@pytest.mark.parametrize(
    "name, path, source, citation, anchor",
    [
        (
            "repeated_in_prose",
            "scripts/source.py",
            '"""needle"""\n# needle\nvalue = needle\n',
            "scripts/source.py:3",
            "needle",
        ),
        (
            "argument_with_hash",
            "scripts/source.py",
            'result = call("needle # argument")\n',
            "scripts/source.py:1",
            "needle # argument",
        ),
        (
            "after_non_ascii_docstring",
            "scripts/source.py",
            '"""\xf1\xf1\xf1\xf1\xf1\xf1\xf1\xf1\xf1\xf1"""; value = needle\n',
            "scripts/source.py:1",
            "value = needle",
        ),
        (
            "odd_separators",
            "scripts/source.py",
            'text = "a\x0cb\u2028c"\nvalue = needle\n',
            "scripts/source.py:2",
            "value = needle",
        ),
        (
            "py_bom",
            "scripts/source.py",
            "\ufeffvalue = needle\n",
            "scripts/source.py:1",
            "value = needle",
        ),
        (
            "ps1_bom",
            "scripts/source.ps1",
            "\ufeffWrite-Host needle\n# needle\n",
            "scripts/source.ps1:1",
            "Write-Host needle",
        ),
        (
            "crlf",
            "scripts/source.py",
            "uno = 1\r\nvalue = needle\r\n",
            "scripts/source.py:2",
            "value = needle",
        ),
    ],
)
def test_049l_w03b_healthy_cases(
    tmp_path, monkeypatch, capsys, name, path, source, citation, anchor
):
    """Before: receive one healthy source and citation.
    During: execute the citation through the guard.
    After: rc is zero without ERROR or AVISO.
    """
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: source},
        {name: f"{citation} {_049l_anchor(anchor)}"},
    )
    assert rc == 0 and "ERROR" not in output and "AVISO" not in output


def test_049l_w03b_yaml_a_mano(tmp_path, monkeypatch, capsys):
    """Before: use a folded scalar written by hand.
    During: keep the complete citation on one YAML line.
    After: the hand-written policy is valid and green.
    """
    motor = tmp_path / "motor"
    motor.mkdir(exist_ok=True)
    (motor / "scripts").mkdir()
    (motor / "scripts" / "source.py").write_text("value = needle\n", encoding="utf-8")
    q = chr(96)
    policy = motor / "scripts" / "guard_wiring_policy.yaml"
    policy.write_text(
        f"wired_via:\n  hand: >-\n    scripts/source.py:1 Ancla: {q}value = needle{q}\n"
        "    description on the next folded line\n",
        encoding="utf-8",
    )
    baseline = motor / "baseline.yaml"
    baseline.write_text("wired_baseline: {}\n", encoding="utf-8")
    monkeypatch.setattr(cgw, "POLICY_PATH", policy)
    monkeypatch.setattr(cgw, "BASELINE_PATH", baseline)
    assert cgw.main(["--motor-root", str(motor)]) == 0
    output = capsys.readouterr().out
    assert "ERROR" not in output and "AVISO" not in output


@pytest.mark.parametrize(
    "name, path, source, citation, anchor, expected",
    [
        (
            "first",
            "scripts/source.py",
            "needle = 1\notra = 2\nneedle = 3\n",
            "scripts/source.py:1",
            "needle",
            "[guard-wiring] ERROR: first: el ancla esta en mas de una linea de codigo (1, 3)",
        ),
        (
            "second",
            "scripts/source.py",
            "needle = 1\notra = 2\nneedle = 3\n",
            "scripts/source.py:3",
            "needle",
            "[guard-wiring] ERROR: second: el ancla esta en mas de una linea de codigo (1, 3)",
        ),
    ],
)
def test_049l_w04_duplicate_code_lines_listed(
    tmp_path, monkeypatch, capsys, name, path, source, citation, anchor, expected
):
    """Before: receive one citation for a duplicated code anchor.
    During: run the duplicate source and its two-line control.
    After: list both code lines exactly, then accept the control.
    """
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: source},
        {name: f"{citation} {_049l_anchor(anchor)}"},
    )
    assert rc == 1
    assert expected in output.splitlines()
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: "needle = 1\notra = 2\n"},
        {name: f"scripts/source.py:1 {_049l_anchor('needle = 1')}"},
    )
    assert rc == 0 and "ERROR" not in output and "AVISO" not in output


@pytest.mark.parametrize(
    "name, bad, cause",
    [
        ("no_quote", "description without citation", "no tiene cita ruta:N o ruta:N-M"),
        (
            "no_number",
            "scripts/source.py:x Ancla: x",
            "no tiene cita ruta:N o ruta:N-M",
        ),
        ("no_anchor", "scripts/source.py:1", "no tiene Ancla: con literal no vacio"),
        (
            "blank_anchor",
            "scripts/source.py:1 Ancla:    ",
            "no tiene Ancla: con literal no vacio",
        ),
        ("list_value", ["x"], "el valor no es una cadena"),
        ("null_value", None, "el valor no es una cadena"),
    ],
)
def test_049l_w05_malformed_values_are_red(
    tmp_path, monkeypatch, capsys, name, bad, cause
):
    """Before: one form element is malformed.
    During: validate one bad value.
    After: the exact red cause is emitted and the control is green.
    """
    if name == "no_number":
        bad = f"scripts/source.py:x {_049l_anchor('x')}"
    if name == "blank_anchor":
        bad = "scripts/source.py:1 Ancla: " + chr(96) + "   " + chr(96)
    _049l_red_green(
        tmp_path,
        monkeypatch,
        capsys,
        {"scripts/source.py": "value = needle\n"},
        name,
        bad,
        cause,
        f"scripts/source.py:1 {_049l_anchor('value = needle')}",
    )


@pytest.mark.parametrize(
    "name, path, body, bad, cause",
    [
        (
            "syntax",
            "scripts/syntax.py",
            "if True print('x')\n",
            "scripts/syntax.py:1 Ancla: print",
            "no se puede analizar",
        ),
        (
            "quote",
            "scripts/quote.py",
            "value = 'unterminated\n",
            "scripts/quote.py:1 Ancla: value",
            "no se puede analizar",
        ),
        (
            "encoding",
            "scripts/encoding.py",
            b"value = '\xff'\n",
            "scripts/encoding.py:1 Ancla: value",
            "no es UTF-8",
        ),
    ],
)
def test_049l_w06_parse_and_encoding_errors_are_red(
    tmp_path, monkeypatch, capsys, name, path, body, bad, cause
):
    """Before: one source has a parser or encoding failure.
    During: validate it and then a healthy source.
    After: the exact red cause is emitted without a traceback.
    """
    if name == "syntax":
        bad = bad.replace("print", _049l_anchor("print"))
    else:
        bad = bad.replace("value", _049l_anchor("value"))
    _049l_red_green(
        tmp_path,
        monkeypatch,
        capsys,
        {path: body, "scripts/source.py": "value = needle\n"},
        name,
        bad,
        cause,
        f"scripts/source.py:1 {_049l_anchor('value = needle')}",
    )


@pytest.mark.parametrize(
    "name, path, source, citation, anchor, expected",
    [
        (
            "single",
            "scripts/source.py",
            "uno = 1\ndos = 2\nneedle = 3\n",
            "scripts/source.py:1",
            "needle",
            "[guard-wiring] AVISO: single: el ancla esta en la linea 3, fuera del rango; sustituye scripts/source.py:1 por scripts/source.py:3",
        ),
        (
            "ranged",
            "scripts/source.py",
            "uno = 1\ndos = 2\nneedle = 3\n",
            "scripts/source.py:1-2",
            "needle",
            "[guard-wiring] AVISO: ranged: el ancla esta en la linea 3, fuera del rango; sustituye scripts/source.py:1-2 por scripts/source.py:3",
        ),
    ],
)
def test_049l_w07_out_of_range_is_an_aviso(
    tmp_path, monkeypatch, capsys, name, path, source, citation, anchor, expected
):
    """Before: receive one citation whose anchor is out of range.
    During: run it and then the corrected citation through the guard.
    After: emit the exact AVISO and accept the corrected citation.
    """
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: source},
        {name: f"{citation} {_049l_anchor(anchor)}"},
    )
    assert rc == 0
    assert expected in output.splitlines()
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: source},
        {name: f"scripts/source.py:3 {_049l_anchor('needle = 3')}"},
    )
    assert rc == 0 and "ERROR" not in output and "AVISO" not in output


@pytest.mark.parametrize("order", [("invalid", "shifted"), ("shifted", "invalid")])
def test_049l_w08_mixed_order(tmp_path, monkeypatch, capsys, order):
    """Before: one red and one displaced declaration coexist.
    During: reverse their policy order.
    After: both diagnostics are emitted and rc is one.
    """
    values = {}
    for name in order:
        values[name] = (
            f"scripts/nope.py:1 {_049l_anchor('x')}"
            if name == "invalid"
            else f"scripts/source.py:1 {_049l_anchor('needle')}"
        )
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {"scripts/source.py": "one\nneedle = 1\n"},
        values,
    )
    assert rc == 1
    assert "[guard-wiring] ERROR: invalid:" in output
    assert "[guard-wiring] AVISO: shifted:" in output
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {"scripts/source.py": "needle = 1\n"},
        {"healthy": f"scripts/source.py:1 {_049l_anchor('needle = 1')}"},
    )
    assert rc == 0 and "ERROR" not in output and "AVISO" not in output


@pytest.mark.parametrize(
    "bad",
    [
        f"scripts/nope.py:1 {_049l_anchor('x')}",
        f"scripts/source.py:1 {_049l_anchor('needle')}",
    ],
)
def test_049l_w08_undeclared(tmp_path, monkeypatch, capsys, bad):
    """Before: a bad or displaced citation accompanies an undeclared guard.
    During: run it with check_new.py.
    After: citation and UNDECLARED diagnostics are both visible.
    """
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {"scripts/check_new.py": "# guard\n", "scripts/source.py": "one\nneedle = 1\n"},
        {"entry": bad},
    )
    assert rc == 1 and "entry" in output and "check_new" in output


def test_049l_w09_process_without_flags_rejects_then_accepts(tmp_path, monkeypatch):
    """Before: run the copied guard without flags or project environment.
    During: declare the copied guard BY-DESIGN in the toy policy.
    After: the false citation is red and the corrected one is green.
    """
    motor = tmp_path / "motor"
    motor.mkdir(exist_ok=True)
    (motor / "scripts").mkdir()
    (motor / "scripts" / "source.py").write_text("value = needle\n", encoding="utf-8")
    shutil.copy2(
        _ROOT / "scripts" / "check_guard_wiring.py",
        motor / "scripts" / "check_guard_wiring.py",
    )
    shutil.copy2(
        _ROOT / "scripts" / "prefix_resolver.py",
        motor / "scripts" / "prefix_resolver.py",
    )
    policy = motor / "scripts" / "guard_wiring_policy.yaml"
    policy.write_text(
        json.dumps(
            {
                "known_unwired": {"check_guard_wiring": "BY-DESIGN: juguete"},
                "wired_via": {
                    "false_call": f"scripts/source.py:1 {_049l_anchor('absent')}"
                },
            }
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.pop("AGENT_PROJECT_ROOT", None)
    command = [sys.executable, "-B", "scripts/check_guard_wiring.py"]
    bad = subprocess.run(command, cwd=motor, env=env, capture_output=True, text=True)
    assert bad.returncode == 1 and "false_call" in bad.stdout
    policy.write_text(
        json.dumps(
            {
                "known_unwired": {"check_guard_wiring": "BY-DESIGN: juguete"},
                "wired_via": {
                    "false_call": f"scripts/source.py:1 {_049l_anchor('value = needle')}"
                },
            }
        ),
        encoding="utf-8",
    )
    good = subprocess.run(command, cwd=motor, env=env, capture_output=True, text=True)
    assert (
        good.returncode == 0
        and "ERROR" not in good.stdout
        and "AVISO" not in good.stdout
    )


def test_049l_w10_real_policy_has_no_red_citations():
    """Before: validate the production wired-via policy.
    During: allow warnings but reject red citations.
    After: no red citation is returned.
    """
    policy = cgw._load_policy(_ROOT / "scripts" / "guard_wiring_policy.yaml")
    errors, _warnings = cgw._wired_via_findings(_ROOT, policy["wired_via"])
    assert errors == []


def test_049l_cache_reads_a_shared_source_once(tmp_path, monkeypatch, capsys):
    """Before: two entries cite one source.
    During: spy on the production read method.
    After: the source is read exactly once and stays green.
    """
    reads = 0
    original = Path.read_text

    def spy(path, *args, **kwargs):
        nonlocal reads
        if path == tmp_path / "motor" / "scripts" / "source.py":
            reads += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {"scripts/source.py": "value = needle\n"},
        {
            "first": f"scripts/source.py:1 {_049l_anchor('value = needle')}",
            "second": f"scripts/source.py:1 {_049l_anchor('value = needle')}",
        },
    )
    assert rc == 0 and "ERROR" not in output and reads == 1


def test_049l_salida_ascii(tmp_path, monkeypatch, capsys):
    """Before: a non-ASCII path and name appear in an AVISO.
    During: escape citation diagnostics for a non-UTF-8 console.
    After: the complete output is ASCII.
    """
    name, path = chr(0x00F1), f"scripts/{chr(0x00F1)}.py"
    rc, output = _049l_run(
        tmp_path,
        monkeypatch,
        capsys,
        {path: "one\nneedle = 1\n"},
        {name: f"{path}:1 {_049l_anchor('needle = 1')}"},
    )
    assert rc == 0 and "AVISO" in output
    assert all(ord(char) < 128 for char in output)


def test_570_d08_arista_en_el_repo() -> None:
    """Before: el repositorio real contiene los dos invocadores del guard.
    During: consulta las aristas que descubre `check_guard_wiring`.
    After: conserva tanto integrate_ticket como prepush_check en el cableado.
    """
    aristas = cgw.wiring_edges(_ROOT).get("check_unblock_trace", [])
    esperado = {"scripts/flight/integrate_ticket.py", "scripts/prepush_check.py"}
    assert esperado.issubset(set(aristas)), (
        f"d-08 repo: aristas={aristas!r} esperado={esperado!r}"
    )


def test_570_d08_arista_en_arbol_temporal(tmp_path: Path) -> None:
    """Before: dos arboles temporales comparten una raiz declarada y el wrapper.
    During: sustituye todas las apariciones del identificador en una copia mutada.
    After: el arbol intacto conserva la arista y el mutado la pierde.
    """
    import ast

    source = (_ROOT / "scripts" / "flight" / "integrate_ticket.py").read_text(
        encoding="utf-8"
    )
    intacta = tmp_path / "intacta"
    mutada = tmp_path / "mutada"
    for root, replacement in (
        (intacta, "check_unblock_trace"),
        (mutada, "other_unblock_guard"),
    ):
        root.mkdir()
        _motor(
            root,
            {
                "scripts/session_closeout.py": "from scripts.flight.integrate_ticket import verify_receipts\n",
                "scripts/flight/integrate_ticket.py": source.replace(
                    "check_unblock_trace", replacement
                ),
            },
        )
        ast.parse(
            (root / "scripts" / "flight" / "integrate_ticket.py").read_text(
                encoding="utf-8"
            )
        )
    edges_intacta = cgw.wiring_edges(intacta, _EMPTY_POLICY).get(
        "check_unblock_trace", []
    )
    edges_mutada = cgw.wiring_edges(mutada, _EMPTY_POLICY).get(
        "check_unblock_trace", []
    )
    assert "scripts/flight/integrate_ticket.py" in edges_intacta, (
        f"d-08 arbol: intacta={edges_intacta!r}"
    )
    assert not edges_mutada, f"d-08 arbol: mutada={edges_mutada!r}"
