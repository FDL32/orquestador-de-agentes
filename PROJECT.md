# Project: orquestador_de_agentes
**Version:** v9.17.1
**State:** READY (2026-12-23) - recent changes cover memory tooling, coordinator and role-session relief, worktree pairs, push checks and secret scanning; the June debt stays open.

## Current Cycle

- 2026-12-23 — `WOT-2026-074b`: `agent_controller.py --strict` remains accepted for compatibility, warns on stderr, and leaves the command result and stdout unchanged for callers.
- 2026-12-23 — `WOT-2026-235e`: the motor `.gitleaks.toml` and installable template no longer exclude paths; an already installed destination keeps its existing path exclusions until it edits its file.
- 2026-11-30 — `WOT-2026-194b`: coordinator rotation records the previous supervisor in `active_roles.ancestro_directo` and rejects a handoff without a valid previous-supervisor identity.
- 2026-11-30 — `WOT-2026-124l`: session-close observations publish `stability_status`; `memory_class` is written only for stable observations, and `validate_schema` still does not check `stability_status`.
- 2026-11-30 — `WOT-2026-124j`: `memory_context.py` exposes `--families` and `--family <domain> --page N`; the index footer reports lessons omitted by family.
- 2026-10-27 — `WOT-2026-129y`: `check_loop_execution.py` counts lenses declared in `agents.json::ensemble_registry.eligible_coverage` as valid and takes the minimum from that declaration.
- 2026-10-26 — `WOT-2026-129u`: the canonical session-role relief protocol lives in `prompts/t3_role_session_relief.md`, with the session-hop prompt pointing to it.
- 2026-10-26 — `WOT-2026-129l`: pre-push lists, without blocking, linked destinations whose `.claude/settings.json` fails the motor control and prints the command to resynchronize them.
- 2026-10-26 — `WOT-2026-129b`: `create_worktree_pair.py --base-ref` selects the base (default `origin/main`) and reports the pair as created only after verification succeeds.
- 2026-10-25 — `WOT-2026-127f`: `memory_consolidate.py --list-expelled` is read-only and `--since Nd` is respected by the consolidation cutoff.
- 2026-10-25 — `WOT-2026-127d/127e`: startup and `memory_context.py --bootstrap` resolve the paired destination automatically (`motor_workspace.txt` first, then a sibling tree whose link points to that motor); memory health measures `MEMORY.md` staleness from its content, with the file date only as fallback; `validate_observations.py` without `--file` and without local observations returns `SKIP` with rc 0.
- 2026-10-25 — `WOT-2026-049f`: `ruff check` no longer writes through a global fix setting; changes require an explicit `--fix`.
- 2026-10-22 — `WOT-2026-114c`: canonical vocabulary lives in `.agent/rules/common/vocabulario_canonico.md`, while `AGENTS.md` retains the pointer and rules.
- 2026-10-22 — `WOT-2026-114b`: the Hermes external context bundle is retired; its builder script and soul prompt are absent.
- 2026-10-21 — SessionStart warns when distilled memory layers L2/L3 are missing, without running a repair action.
- 2026-10-12 — `WOT-2026-049c`: `backlog_triage_writer.py write` is the sole triage-DAG writer and preserves the previous DAG before atomically writing the new one.
- 2026-10-12 — `WOT-2026-098b` (commits `84f4da6` + `e83a82e`): `agents.json` carries the `revisor` role, and `bus/review_bridge.py` uses `scripts/check_role_models_distinct.py` to reject a review when Builder and Revisor share a model; when `agents.json` has `asignaciones`, SessionStart renders the assignment panel.
- 2026-10-12 — `prompts/persona_system.md` (commit `e83a82e`): Persona-0/1/2/3 naming formalizes the four-layer execution vocabulary and its layer correlation.
- 2026-10-12 — Vocabulary harmonization (commit `a2fa2c5`): `AGENTS.md` documents four role categories and keeps the three independent code enums distinct.
- Historical cycle (June): see `CHANGELOG.md` and `git log` for the retained implementation trace.
- Open prioritized debt: `--check-contract` does not require a contract from every skill with `role: manager|builder`; in `scripts/discover_skills.py`, `_validate_frontmatter_contract_opt_in` lets one without `source_prompt` or `contract_id` pass. Normalize the documented `archive/` versus `_archive/` contract, and continue extracting responsibilities from `.agent/agent_controller.py`.

## Current readiness

- Canonical close complete: bus reconstruction, suite stabilization, encoding guard hardening and CEM v0 are published.
- Review packet hardening published locally for `WT-2026-249a/249b/249c`: stale-orphan CLI contract aligned, `BUILDER_BRIEF_*` excluded from workspace residue guards, and NDJSON decision parsing hardened for OpenCode review flows.
- Git hygiene hardening published locally: portable text surfaces now normalize to LF through `.gitattributes`, reducing false diffs in docs/config/memory updates on Windows. Este endurecimiento no sustituye el alcance pendiente de `WT-2026-248b`.
- Focused closeout/preflight verification: 120 tests passed; Ruff check and
  format clean on the changed surfaces.
- Next strategic front: follow-ups WOT derivados de la auditoria, sin reabrir
  los tickets funcionalmente correctos del lote E0-E6.

## Repomix Context Integration (WT-2026-182)

The system integrates `repomix` as a compressed context layer for agent bootstrapping:

- **Bootstrapping:** On session start, `launch_agent_terminals.ps1` runs `npx repomix --compress`
  to generate `.agent/context/repomix.xml`, which is injected as an explicit context file for
  the Builder agent (via `-f` flag). Gives agents instant "X-ray vision" of the workspace.
- **Config:** A `repomix.config.json` template is provisioned to the workspace root by
  `install_agent_system.py` (from `agent_system/templates/repomix.config.json`).
- **Repo-Compare:** The `skills/repo-compare/` skill uses repomix locally (`.session/repomix_local.xml`)
  and optionally for remote repos (`.session/repomix_remote.xml`) to accelerate comparisons.
- **Failure tolerance:** If `npx repomix` fails or times out (>15s), the session continues
  without the compressed context — no blocking.

## Source of truth

> See `[AGENTS.md](AGENTS.md)` for the canonical runtime paths and operational contract.

- Destination projects declare `Ticket prefix: XXX` in their local `PROJECT.md` (or via `--install --prefix XXX`) and use `XXX-YYYY-NNN`; this motor keeps `WP-YYYY-NNN`.

## System Health Audits

- Auditoria periodica de salud en tres capas (`repo_motor`, `repo_destino`,
  integracion) tras cambios. **El motor ejecuta; el destino conserva la evidencia.**
- Recolector determinista read-only: `scripts/collect_system_health.py` (es
  RECOLECTOR, no auditor; el juicio adversarial lo hace el agente via skill
  `/audit-system-health` y `prompts/audit_post_change_system_health.md`).
- Evidencia inmutable en el destino: `.agent/audits/system_health/general_audit_YYYYMMDD[_HHMM]/`
  con indice estable `INDEX.md`. No se sobrescriben auditorias previas.
- Suite roja bloquea el saneo ejecutable, no la documentacion de la auditoria.

## Ticket System Contract

- Every new plan starts from a base ticket ending in `a`.
- There is no canonical plan without an `...a` ticket; that ticket defines the
  first complete deliverable and the base closeout of the cycle.
- Tickets `...b`, `...c`, `...d` and later letters are reserved for:
  - splitting long plans into smaller deliverables;
  - formalizing fixes discovered after the `...a` closeout;
  - absorbing follow-up hardening without polluting the original base ticket.

## Bus Recovery Rule

- When a shell-launched Builder does not carry the bus to canonical
  termination, the priority is root-cause analysis, not forcing a superficial
  close.
- The durable workflow is:
  1. diagnose why the bus did not reach terminal state;
  2. close the corresponding `...a` ticket through chat to keep commits clean;
  3. open derived tickets `...b`, `...c`, `...d` for the concrete fixes;
  4. implement those fixes through chat rather than trying to repair the bus
     through the same broken live bus path.
- Operational rule: avoid fixing the bus "through the bus" unless the ticket is
  explicitly about recovery semantics and the evidence justifies that path.

## OpenCode Permission Preflight

- If a Builder ticket needs to touch files outside `.agent/collaboration/` or
  `scripts/`, the plan or launcher bootstrap must verify before launch that
  those paths are permitted in `.opencode/opencode.json`.
- If the required paths are not permitted, startup must fail fast with a clear
  diagnostic instead of letting the Builder run blind and discover the gap only
  after partial execution.
- The work plan can correctly declare the intended surfaces and still be
  insufficient on its own: what failed in practice was not the plan, but the
  missing alignment between that plan and the backend permission layer.
- For OpenCode specifically, the effective allowlist may need the destination
  root wildcard itself (for example `repo_destino\*`), not only individual
  files, because the backend can resolve reads as an `external_directory`
  request over the enclosing tree.
- For documentation tickets in `repo_destino`, declaring `Files Likely Touched`
  is not enough. The backend must also have real access to those declared
  surfaces, or the Builder cannot execute the contract it was given.
- The tracked `.opencode/opencode.json` in `repo_motor` must stay path-agnostic
  and portable. Workspace-specific `external_directory` permissions belong to
  runtime injection by the launcher and must be restored after the Builder run,
  not committed as absolute paths to one local `repo_destino`.
