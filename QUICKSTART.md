# Quickstart

Use this file to start the template in a fresh project, relaunch the terminal-driven workflow, or begin the next planning cycle after canonical closure.

> **Onboarding de agente nuevo:** si arrancas una sesion limpia con un agente que no conoce el repo, pega primero el bootstrap canonico en `prompts/orchestrator_session_bootstrap.md`. Eso lo orienta sobre roles, archivos canonicos y reglas sin gastar contexto cargando docs completas.
> **Memoria existente:** antes de empezar, revisa `.agent/runtime/memory/MEMORY.md` (indice corto) y `.agent/runtime/memory/observations.jsonl` (historial completo). Si la memoria esta vacia o ausente, se construye al cerrar el primer ciclo.

Namespace de tickets:
- Cada `repo_destino` declara su prefijo en `PROJECT.md` como `Ticket prefix: XXX`.
- Este repositorio usa `WOT-YYYY-NNNx` en el dogfooding actual, pero es solo
  una instancia de referencia; cualquier destino puede declarar su propio
  prefijo.
- `WP-YYYY-NNN` aparece en historia legacy; no lo uses para tickets nuevos salvo repos antiguos que todavia declaren ese prefijo.

## Motor vs Workspace

The motor is the code in `orquestador_de_agentes/`. It is code-only and does not own the active ticket state.

The active workspace is always the `.agent/` of the project you are operating on:
- `orquestador_de_agentes_workspace/.agent/` as an author reference workspace
- `<destino>/.agent/` for any destination project

Inside each workspace, `collaboration/` is the live operational surface for that project:
- `work_plan.md`
- `execution_log.md`
- `TURN.md`
- `STATE.md`
- `review_queue.md`
- `backlog.md`
- `notifications.md`

Rule of separation:
- Never treat `orquestador_de_agentes/.agent/collaboration/` as the source of truth for an active project ticket.
- Always route the ticket to the workspace selected by `AGENT_PROJECT_ROOT` or by the workspace's `motor_destination_link.json`.
- When changing projects, regenerate the workspace-specific link and keep collaboration state local to that project.

Common switching pattern:

```powershell
$env:AGENT_PROJECT_ROOT = "C:\ruta\a\repo_destino"
python C:\ruta\a\orquestador_de_agentes\.agent\agent_controller.py --validate --json --project-root $env:AGENT_PROJECT_ROOT
```

To operate on another destination, replace `AGENT_PROJECT_ROOT` with that project's root. The collaboration files under that project's `.agent/` stay local to that project.

## 0. Reproducible launcher

The recommended way to start the three canonical terminals is the repo-local launcher:

```powershell
.\scripts\launch_agent_terminals.ps1
```

The launcher performs a comprehensive startup hygiene check before opening any window:
- Compares `.agent/collaboration/work_plan.md`, `.agent/collaboration/TURN.md` and `.agent/collaboration/STATE.md` to ensure alignment (strict by default, abort on drift)
- Closes stale project sessions before preflight so old supervisor or bridge windows cannot reattach to the previous ticket
- Clears a stale `manager_bridge_state.json` cursor when it points to an older ticket
- Clears a stale `supervisor_state.json` cursor when it points to a different ticket than `work_plan.md`
- Launches Builder only when `.agent/collaboration/TURN.md` says `BUILDER` or when manual override is specified via `-BuilderPrompt`
- Prevents duplicate Builder sessions scoped to the current project using a lock file
- Closes stale project sessions from previous tickets before opening the next cycle
- Reads the active ticket from `.agent/collaboration/work_plan.md` and applies the prompt automatically
- Resolves the current PowerShell host, Codex CLI and OpenCode executable dynamically instead of pinning one extension build
- Emits short reports per launched window for clarity
- **OpenCode integration (historical: WP-2026-067)**: When the Builder backend is OpenCode, the launcher invokes `opencode run "<msg>" --agent builder --model <model> --dir <root> -f <canonicals>` with a composed prompt from the active ticket, model read from `.opencode/opencode.json`, and canonical files attached. No manual paste required.

The launcher opens windows independently for each agent:
- **Supervisor window**: Runs `python scripts\ticket_supervisor.py --reactive --project-root <workspace>`
- **Review Bridge window**: Runs `python scripts\manager_review_bridge.py --watch --backend-path <path>`
- **Builder window**: Opens OpenCode with the active ticket prompt and the Builder contract in `.opencode/agents/builder.md` (only when appropriate)

Use `-StrictLaunch:$false` to skip strict validation. The launcher still cleans stale or corrupt bridge state in both modes, but strict mode additionally aborts on alignment drift before opening windows.
In flexible mode, the preflight output also reports whether `manager_bridge_state.json` and `supervisor_state.json` were repaired.

The launcher is intelligent:
- Always launches Supervisor and Review Bridge (if enabled).
- Launches Builder when the active role in `.agent/collaboration/TURN.md` is `BUILDER` or when `-BuilderPrompt` is provided for manual override.
- Prevents duplicate Builder sessions scoped to the current project using a lock file.
- Closes stale project sessions from previous tickets before opening the next cycle.
- Reconciles stale supervisor runtime state so the next ticket does not inherit a previous `active_ticket`.
- Schedules cleanup for the manager prompt temp file after the Review Bridge starts.
- Cleans up old bridge state to avoid carrying over tickets between sessions.
- **OpenCode backend (historical: WP-2026-067)**: Composes the prompt from the active ticket, reads the model from config, and attaches canonical files via `-f`.

Optional manual Builder auto-run (for testing or override):

```powershell
.\scripts\launch_agent_terminals.ps1 -BuilderPrompt "Actua como BUILDER para [NEXT_TICKET]. Lee .agent/collaboration/TURN.md, .agent/collaboration/work_plan.md, .agent/collaboration/execution_log.md, .agent/collaboration/STATE.md y PROJECT.md. Implementa solo [NEXT_TICKET] siguiendo .agent/collaboration/work_plan.md. No cambies el alcance. No reescribas el plan. Registra evidencia clara en .agent/collaboration/execution_log.md. Mantente en el runtime bus-first y evita editar .agent/collaboration/TURN.md, .agent/collaboration/STATE.md o .agent/collaboration/execution_log.md a mano. Ejecuta ruff y pytest-safe sobre lo tocado. Ejecuta python .agent\agent_controller.py --mark-ready --json --force al final."
```

**Note:** When the Builder backend is OpenCode (default for this repo), the launcher automatically composes the prompt and invokes `opencode run` with the model from `.opencode/opencode.json` and canonical files attached. The manual paste step from WP-2026-066 and earlier is no longer required.

OpenCode model selection lives in the repo-local config in:

```text
.opencode/opencode.json
```

The `model` field in that file is the place to switch the AI used by OpenCode.
The tracked config should remain portable: do not commit workspace-specific
`external_directory` paths there. The launcher injects the active
`repo_destino` permissions at runtime and restores the original file after the
Builder run. The current default model is `opencode-go/deepseek-v4-flash`.

## 0b. Role-to-backend mapping

Builder, Manager, and Revisor are roles; the backend can vary.
The Revisor (Persona-2, Capa 1.5) MUST use a backend/model different from the Builder
(this is a hard condition per `AGENTS.md` and `prompts/persona_system.md`).

| Backend | Builder use | Manager use | Revisor use | Where to configure |
|---------|-------------|-------------|-------------|--------------------|
| OpenCode | Default Builder sessions for this repo | N/A for review flow | N/A for review flow | `.opencode/opencode.json` and `.opencode/agents/builder.md` |
| Claude Code | Chat-driven builder sessions or terminal sessions | Review bridge / orchestration | Can be used for Revisor (when different from Builder backend) | Claude Code app/session settings |
| Codex | File-driven builder or manager runs | Review bridge and terminal orchestration | Can be used for Revisor (when different from Builder backend) | `~/.codex/config.toml` |
| Cline | VS Code agent manager for Builder or Manager tasks | Manual review or bridge-like workflows | N/A | `~/.cline/data/settings/cline_mcp_settings.json` |
| Kilo | Alternate Builder or Manager backend when explicitly selected | Alternate Builder or Manager backend when explicitly selected | Can be used for Revisor (when different from Builder backend) | `~/.config/kilo/kilo.jsonc` |

Rule for Revisor: the Revisor's backend/model MUST differ from the Builder's.
Use `ensemble_dispatch.py loop-round` to dispatch the Revisor with a different model.
See `scripts/check_role_models_distinct.py` for the mechanical gate that enforces this.

## 0c. Startup Templates

`WP-2026-040` introduced startup templates by role/backend to eliminate manual prompt copying. `WP-2026-041` added automated review loop reusing templates with previous feedback. `WP-2026-042` achieved canonical closure with full archival and documentation synchronization. `WP-2026-043` hardened the closeout boundary so completion required explicit Manager approval before returning to `COMPLETED`, and the repository is now back in idle clean state. `WP-2026-066` aligns integration tests and public documentation with the recovered baseline.

If you need a clean restart after an interrupted session, use the supervisor directly:

```powershell
Set-Location <repo_root>

python scripts\ticket_supervisor.py --once --project-root <workspace>
```

Regla operativa:
- Builder, Manager y Supervisor comparten la misma estructura de arranque.
- El launcher inyecta `ticket_id`, `work_plan`, `close_command`, `role` y `backend`.
- Si cambias backend durante un ticket, actualiza `.agent/collaboration/TURN.md`, `.agent/collaboration/STATE.md`, `.agent/collaboration/execution_log.md` y `.agent/collaboration/notifications.md`.

## 0d. Motor dev worktree

El motor (`orquestador_de_agentes`) se consume en dos modos: sync-copia
(instalacion que copia archivos hacia un destino) y runtime-en-vivo (los
destinos invocan scripts del motor con el checkout principal como `cwd`). Si
un ticket del motor se trabaja a medias directamente sobre ese checkout
principal, los guards que auditan destinos leen un arbol de trabajo sucio o
a mitad de cambio, contaminando corridas que no tienen nada que ver con el
ticket en curso. Para evitarlo, el desarrollo del motor usa una worktree de
git separada, dedicada exclusivamente a trabajar y cerrar tickets.

Modelo de ramas (invertido respecto a lo intuitivo): la worktree
`orquestador_de_agentes_dev` es la que lleva la rama `main` -- ahi se
trabaja y desde ahi se pushea. El checkout principal
(`orquestador_de_agentes`) queda en estado DETACHED, apuntando siempre al
commit de `origin/main` ya cerrado; es el checkout de solo consumo que usan
los destinos. Este reparto es obligatorio porque git no permite que la
misma rama este checked-out en dos worktrees a la vez: intentar crear la
worktree con `main` mientras el checkout principal todavia la lleva falla
con `fatal: 'main' is already used by worktree at '<principal>'`.

Creacion, en dos pasos secuenciales (el orden importa: el detach va
siempre antes del `worktree add`):

```powershell
# Paso 1, desde el checkout principal: lo deja sin rama, mismo commit, arbol intacto
git checkout --detach

# Paso 2, solo despues del paso 1: crea la worktree-dev en `main`
git worktree add ..\orquestador_de_agentes_dev main
```

`git worktree list` debe mostrar entonces exactamente dos entradas: el
checkout principal como `(detached HEAD)` y `orquestador_de_agentes_dev`
como `[main]`, ambas en el mismo commit.

La worktree necesita su propio venv (no comparte el `.venv` del checkout
principal, porque el tooling de calidad resuelve el interprete relativo a
la raiz del proyecto que audita en cada invocacion): desde
`orquestador_de_agentes_dev`,

```powershell
uv venv
uv sync
```

La suite canonica se corre desde la worktree, con su propio interprete:

```powershell
$env:RUN_PYTEST_SAFE_MANAGER = "<quien la lanza>"
.venv\Scripts\python.exe scripts\run_pytest_safe.py --level all
```

`--level all`, y cualquier corrida sin un fichero concreto `test_*.py`, requiere
esa marca autodeclarada antes de la orden; sin ella el runner sale con 77. La
marca evita una corrida accidental, no acredita una identidad.

Ciclo de cierre de un ticket trabajado en la worktree-dev: el push es
normal (`git push origin main`, sin cambios, porque `main` ya vive ahi) (desarrollo sin vuelo activo; con vuelo activo el push queda diferido: `.agent/rules/common/flight_push_policy.md`).
Tras el push, el checkout principal se pone al dia SOLO con:

```powershell
git fetch
git checkout --detach origin/main
```

(no `git pull --ff-only`: no aplica sobre un HEAD sin rama). Nunca se
trabaja un ticket directamente en el checkout principal.

Desmontaje de la worktree-dev, desde el checkout principal:

```powershell
git worktree remove ..\orquestador_de_agentes_dev
git checkout main
```

Si `git worktree remove` falla porque la worktree-dev tiene cambios sin
commitear, la via limpia es revisar y **commitear o `git stash`** esos cambios
en la worktree antes de reintentar el `remove`; `git worktree remove --force`
descarta esos cambios sin recuperacion y solo debe usarse con decision explicita
(checkpoint humano). `git worktree prune` NO descarta una worktree sucia: solo
limpia metadatos huerfanos de worktrees ya borradas a mano del disco. El segundo
comando (`git checkout main`) re-ata la rama `main` al checkout principal,
devolviendolo al estado pre-ticket.

Nota de futuro: un canal estable (tag o rama dedicada) para que los
destinos consuman siempre una version fija y probada del motor, en vez del
ultimo commit de `main`, queda fuera de este procedimiento -- es un riesgo
distinto (estabilidad de version, no suciedad del checkout) y se deja como
trabajo futuro separado.

Nota de alcance: el criterio de campo "un ticket completo trabajado en la
worktree deja el checkout principal limpio en cada fase de su ciclo" se
verifica la primera vez que un ticket del motor se trabaje siguiendo este
procedimiento completo, no en el ticket que crea la worktree por primera
vez.

Existe tambien `scripts/setup_dev_worktree.ps1`, que automatiza los pasos
de creacion (detach, worktree add, venv) de forma idempotente y expone
`-Remove` para el desmontaje y `-WhatIf` para previsualizar sin ejecutar;
ver la cabecera del script para el detalle de codigos de salida.

## 1. Preflight

```powershell
python .agent\agent_controller.py --validate --json --force
```

If validation is clean, the template is ready to run.

## 2. Terminal-driven startup

For the current active ticket, the launcher follows `.agent/collaboration/work_plan.md`. If the repository is idle, begin the next planning cycle with:

1. **Manager creates new `.agent/collaboration/work_plan.md`** with the next approved ticket
   - En un proyecto destino, el ID debe usar el namespace local definido en `PROJECT.md` (`XXX-YYYY-NNN`), no el del motor. El instalador escribe este prefijo con `--install --prefix XXX`.
   - Cada proyecto mantiene su propio `.agent/collaboration/`; no copies planes entre motor y destino.
2. **Validate clean state**: Run `python .agent\agent_controller.py --validate --json --force`
3. **Launch terminals**: Use `.\scripts\launch_agent_terminals.ps1` for template-based startup

### Terminal 1: Builder (when active ticket is ready)

The Revisor (Persona-2) runs separately when the 4-layer pattern is active.
See section 0b and `prompts/agent_execution_modes.md` for when the Revisor is dispatched.

```powershell
code .
```

In VS Code, open OpenCode and launch the Agent Manager.
The launcher will automatically apply the correct Builder prompt for the active ticket when the backend is OpenCode.

**Automatic prompt composition (OpenCode backend):**
When the Builder backend is OpenCode, the launcher composes the prompt from the active ticket and invokes:

```powershell
opencode run "<msg>" --agent builder --model <model> --dir <root> -f <canonicals>
```

Where:
- `<msg>` is composed from `ticket_id` with closure instructions
- `<model>` is read from `.opencode/opencode.json`
- `<canonicals>` are `.agent/collaboration/work_plan.md`, `TURN.md`, `execution_log.md`, `STATE.md`, and optionally `PLAN_<ticket>.md` / `AUDIT_<ticket>.md`

No manual paste is required.

### Terminal 2: Supervisor

```powershell
python scripts\ticket_supervisor.py --reactive --project-root <workspace>
```

Supervisor prompt, if you need to run it manually:

```text
Actua como SUPERVISOR del flujo terminal-driven.
Mantén la cola coherente.
No permitas trabajo fuera del ticket activo.
Si el ticket pasa a READY_FOR_REVIEW, deja que el review bridge dispare la revision.
Si el ticket se cierra, prepara el siguiente turno sin inventar tickets.
```

### Terminal 3: Review Bridge

```powershell
python scripts\manager_review_bridge.py --watch --backend-path "<path-to-codex.exe>"
```

Manager review prompt, if you need to run it manually:

```text
Actua como MANAGER reviewer para el ticket activo definido en .agent/collaboration/work_plan.md.
Revisa la implementacion contra .agent/collaboration/work_plan.md y .agent/collaboration/execution_log.md.
Decide solo: APPROVE, CHANGES o INSPECT.
Si apruebas, deja evidencia de aprobacion y permite el paso a READY_TO_CLOSE.
Si pides cambios, enumera solo los ajustes necesarios.
No amplíes el plan.
No reescribas el ticket entero.
```

## 3. What each terminal does

- **Builder**: Implements approved tickets following `.agent/collaboration/work_plan.md`, registers evidence in `.agent/collaboration/execution_log.md`, executes quality gates, and performs mandatory closure protocol.
- **Supervisor**: Orchestrates the sequential queue via terminal-driven workflow, synchronizes `.agent/collaboration/TURN.md`, `.agent/collaboration/execution_log.md`, and `.agent/collaboration/notifications.md`, advances the queue when appropriate.
- **Review Bridge**: Launches Manager review automatically when tickets reach READY_FOR_REVIEW, handles APPROVE/CHANGES decisions with deterministic flow.
- **Revisor (Persona-2, Capa 1.5)**: Independent adversarial review run by a backend/model different from the Builder. Dispatched via `ensemble_dispatch.py loop-round` when the 4-layer execution pattern is active. Not launched as a separate terminal by default; run on demand or via the ensemble dispatch protocol.

Note: the 4-layer execution pattern (Orquestador/Manager/Builder/Revisor) from
`AGENTS.md` adds the Revisor as an independent review layer. The terminal model
above covers the basic 3-agent workflow; the Revisor layer is activated when
needed (see `prompts/agent_execution_modes.md`).

Important:
- These surfaces belong to the active workspace, not to the motor repository itself.
- If you are working in `orquestador_de_agentes_workspace`, the canonical files are `orquestador_de_agentes_workspace/.agent/collaboration/*`.
- If you are working in another destination, use that destination's `.agent/collaboration/*`.

## 3b. Flujo operativo para Builder

Builder follows this sequence for each ticket:

1. **Read Context:** Read `.agent/collaboration/TURN.md`, `.agent/collaboration/work_plan.md`, `.agent/collaboration/execution_log.md`, `.agent/collaboration/STATE.md`, `PROJECT.md`.
2. **Implement:** Execute only the active ticket scope using allowed tools and files. Treat `Files Likely Touched` as a hard whitelist. Do not widen scope without Manager approval.
3. **Register Evidence:** Document all changes with timestamps and commands in `.agent/collaboration/execution_log.md`.
4. **Quality Gates:** Run `ruff check`, `pytest-safe`, `pip-audit` on touched files.
5. **Closeout Post-Review:** Execute mandatory closure protocol. The hard scope gate will block `--mark-ready` if any changed files are outside the whitelist unless `--scope-override "reason"` is used.

## 3c. Cierre Post-Review Repetible

After implementation and before reporting work done:

```powershell
python .agent/agent_controller.py --mark-ready --json --force
```

This command:
- Marks the ticket as `READY_FOR_REVIEW` in `.agent/collaboration/execution_log.md`
- Updates `.agent/collaboration/TURN.md` to Manager/REVIEW_WORK
- Regenerates `.agent/collaboration/STATE.md` with current status
- Validates no drift between canonical files
- Emits event for Supervisor and Review Bridge detection
- Leaves the runtime easier to reconcile on the next confirmed closeout because stale cursor files are treated as disposable runtime artifacts.

**Do not consider work finished without executing this command.** It ensures the release is repeatable and reduces post-review drift.

## 4. Reconciliación si Supervisor/Bridge ya están en ejecución

If you see stale state (e.g., Supervisor still watching an old ticket), you must reconcile:

```powershell
# Terminal 1: Kill existing Supervisor/Bridge if they are running
# (Ctrl+C in the terminal, or use Task Manager if needed)

# Terminal 2: Reconcile state
python scripts/ticket_supervisor.py --once --project-root <workspace>

# Then restart Supervisor in reactive mode
python scripts/ticket_supervisor.py --reactive --project-root <workspace>

# And restart the Review Bridge
python scripts/manager_review_bridge.py --watch --backend-path "..."
```

**Why:** Supervisor caches runtime state. If you execute `--mark-ready` while Supervisor is still watching an old ticket, it may not detect the transition immediately. A restart ensures clean reconciliation. Do not delete `.agent/runtime/manager_bridge_state.json`; keep the cursor so the bridge does not replay an already-reviewed ticket.

## 5. Si empiezas desde chat en vez de terminal

> Comparativa completa de modos (chat-driven vs terminal-driven, cuándo usar cada uno, transiciones): ver [INTERACTION_MODES.md](INTERACTION_MODES.md). Esta sección cubre solo el atajo operacional.

Use the current ticket, then update:
- `.agent/collaboration/TURN.md`
- `.agent/collaboration/work_plan.md`
- `.agent/collaboration/execution_log.md`
- `.agent/collaboration/notifications.md`
- `.agent/collaboration/STATE.md`

Si lo que te piden es orquestar un OBJETIVO (no un ticket ya formado): actua de Manager con el nucleo portable
`prompts/manager_orchestrator_loop.md` y su adaptador `prompts/manager_orchestrator_loop_adapter_motor.md`.

## 6. Comandos diarios

> Comandos de instalación y sincronización: ver [AGENTS.md sección "Comandos principales"](AGENTS.md#comandos-principales). Esta sección cubre solo los comandos del ciclo diario (validate, tests, lint).

### Preflight de entrega (antes de git push)

```powershell
python scripts/prepush_check.py
```

Este comando canonico ejecuta en secuencia fija:
1. Delivery Hygiene Check (hooks mutadores, artefactos generados, arbol limpio)
2. Ruff Check (linting de Python)
3. Ruff Format Check (formato de codigo)
4. Agent Controller Validate (validacion de tickets)
5. Git Status Check (arbol sin cambios)
6. Validate All (skills, informacional - no bloqueante)

Si el preflight falla:
- Ejecute la pasada mutadora manualmente: `uv run pre-commit run --all-files --hook-stage pre-commit`
- Corrija los errores reportados
- Vuelva a ejecutar `python scripts/prepush_check.py` hasta que todos los checks bloqueantes pasen
- Solo entonces proceda con `git push`

### Quality gates diarios

```powershell
python scripts/run_pytest_safe.py -- tests/unit/test_<fichero>.py
ruff check .
python scripts/pip_audit_project.py
python .agent/agent_controller.py --health
```

Esta orden focal no pide la marca; para la suite entera, usa el bloque «Suite canónica» de la sección 0d.
Prefer `scripts/run_pytest_safe.py` for normal Windows runs. Use raw `pytest` only for targeted diagnostics when the environment is already safe.

**Loop rapido vs cierre canonico (WOT-2026-011g).** El `pytest` crudo, `-k`,
`--select-from-diff` o `--level unit` son `loop rapido`: diagnostico local, no
evidencia de cierre. El `cierre canonico` de un ticket exige la suite canonica
(`python scripts/run_pytest_safe.py --level all` contra el commit que se entrega,
`last-run.json` con `tested_commit_sha == HEAD` y `exit_code=0`), `validate 0/0` y
`mark-ready` con eventos reales. Nunca presentes evidencia de loop rapido como
handoff o cierre. Politica canonica en `prompts/orchestrator_launch_builder.md`.

**Duracion de `--level all` y timeout (WOT-2026-041h).** La suite canonica tarda
**~906s medidos** (snapshot de fecha; mide la duracion real con la corrida del comando) (~15 min). Muchos harness imponen un timeout por defecto de
**900s**, asi que la corrida muere **por 6 segundos** y deja `last-run.json` con
`exit_code: None` + `finished_at: None` -- que significa **NO TERMINO**, no
"fallo". Usa un timeout **>= 1800s**. Coste medido de no saberlo: ~1h de sesion.

**Corre la suite con el `.venv` del repo.** `resolve_test_interpreter` prefiere
el `.venv` solo cuando el workspace activo != motor; en el caso motor cae a
`sys.executable`, que puede ser el Python del sistema **sin las deps**. Desde
WOT-2026-041h el runner emite un `[WARN]` nombrando ambas rutas antes de
arrancar. Es WARN y no bloqueo a proposito: CI, tox, `uv run` y pipx son casos
legitimos. Si lo ves, comprueba que no te faltan deps antes de fiarte del rojo.

El comando `--health` proporciona un resumen operativo derivado de manifests y estado canónico.

### Auditoría de salud del sistema (periódica, tras cambios)

```powershell
python scripts/collect_system_health.py --motor-root <repo_motor> --project-root <repo_destino> --mode auto
```

El motor ejecuta el recolector (read-only); el agente completa el juicio adversarial
con la skill `/audit-system-health` (`prompts/audit_post_change_system_health.md`). La evidencia
inmutable queda en `<repo_destino>/.agent/audits/system_health/general_audit_YYYYMMDD[_HHMM]/`.
El recolector NO emite veredicto: solo recolecta evidencia y señales críticas.

### Session close (canonical entrypoint)

Al final de una sesión de trabajo, usa el controlador directamente en lugar de invocar scripts sueltos:

```powershell
python .agent/agent_controller.py --session-close --project-root .
```

Este comando:
- Delega en `scripts/session_closeout.py` (prepush_check, audit, observaciones, memoria, archivado).
- Reusa los flags `--dry-run`, `--skip-slow`, `--ticket`, `--tickets`.
- Es idempotente: si `STATE.md` ya muestra `COMPLETED` sin `--force`, termina sin relanzar el cierre.
- Sincroniza `STATE.md` a `COMPLETED` tras un cierre real, dejando el bus y las proyecciones listos para el siguiente ciclo.

### Sellos largos: usa un checkout de prefijo corto

Sintoma: fallos homogeneos `remote: error: unable to write file ... origin.git`
en sandboxes `tests/sandbox/test_runtime/session_N/...` que queman 40-48 min sin
senal previa.

Causa: el MAX_PATH de Windows (260) se excede con prefijos de cwd largos. Medido:
<= 53 chars verde (139/139), >= 94 chars rojo (13/13 y 132 failed). Los worktrees
bajo `.kilo\worktrees\` (~90-95 chars) son zona de riesgo por defecto.

Remedio: corre la suite/sello desde un checkout de prefijo corto tipo
`C:\Users\fdl\AppData\Local\Temp\kilo\<id>` (36 chars).

El runner AVISA: el preflight emite un WARN no bloqueante por stderr si el cwd
excede 53 chars (no cambia exit codes, no bloquea).

En el cierre de un ticket (`orchestrator_launch_builder.md` "Cierre final tras
aprobacion" y `manager_review.md` Paso 5-bis remiten aqui):

- **Precondicion de ruta.** Si el worktree no cumple el techo de arriba, crea un
  `git worktree` en el HEAD a cerrar bajo una ruta corta y ejecuta DESDE ESE MISMO
  CHECKOUT la suite y la puerta de cierre (`--mark-ready`/`--manager-approve`).
  Para `delivery_authority: repo_motor` el sello `last-run.json` vive en el
  runtime del checkout del motor que corrio la suite; para `repo_destino` se lee
  del destino (`assert_canonical_suite_green`, `scripts/pre_handoff_guard.py`).
  Declara la ruta usada en el informe.
- **Clasificacion antes de reportar.** Antes de REPORTAR al Manager un rojo de la
  suite, el Builder descarta rojo de ENTORNO: si la corrida emitio el WARN de
  prefijo largo o los fallos son de sandbox git (`unable to write file`,
  `Filename too long`), repite la suite desde un checkout que cumpla el techo.
  Solo un rojo que sobrevive se reporta y produce el `CHANGES` de 039m
  (`manager_review.md`, Reingreso unico, Pasos 1-5 integros).

## 7. Multi-Ticket Integration Smoke

Para validar la seguridad multi-ticket y que tickets consecutivos no arrastran estado:

```powershell
python scripts/run_pytest_safe.py tests/integration/test_multi_ticket_integration_smoke.py -q
```

Este smoke test de `WP-2026-039` ejecuta tres escenarios deterministas:
- **Escenario A**: Recorrido feliz completo con APPROVE limpio.
- **Escenario B**: CHANGES una vez, re-implementacion y APPROVE en segundo intento.
- **Escenario C**: Cierre directo canónico sin review.

Verifica alineacion canónica antes de cada lanzamiento y ausencia de residuos entre tickets.

## 8. Cierre de sesión

Antes de terminar una sesión de trabajo, ejecuta estos pasos para que el motor quede listo para la siguiente sesión o para ser usado como base en un nuevo proyecto.

### Ruta canónica (recomendada)

Desde el controlador central, en un solo comando:

```powershell
python .agent/agent_controller.py --session-close --project-root .
```

Este comando ejecuta la pipeline completa de cierre (prepush_check, audit local, validación de ticket prose, observaciones por ticket, consolidación de memoria, archivado de artefactos y verificación de portabilidad) y sincroniza `STATE.md` a `COMPLETED`. Es idempotente: si la sesión ya está cerrada, sale con exit 0 sin relanzar la pipeline a menos que se use `--force`.

Flags adicionales:
- `--dry-run` — previsualiza el cierre sin ejecutar pasos destructivos.
- `--skip-slow` — salta observaciones por ticket y consolidación de memoria.
- `--ticket WP-YYYY-NNN` — cierra un ticket específico.
- `--tickets WP-A,WP-B` — cierra múltiples tickets específicos.

### Ruta manual (pasos individuales)

```powershell
# 1. Archivar artefactos de planificación cerrados (PLAN/AUDIT del workspace activo)
python scripts/archive_collaboration_artifacts.py

# 2. Mover PLAN/AUDIT que hayan quedado en la raíz (el archivador no los recoge)
python -c "
import shutil; from pathlib import Path
archive = Path('.agent/collaboration/_archive/plan_audit')
archive.mkdir(parents=True, exist_ok=True)
moved = []
for p in list(Path('.').glob('PLAN_WP-*.md')) + list(Path('.').glob('AUDIT_WP-*.md')):
    shutil.move(str(p), archive / p.name); moved.append(p.name)
print('Moved:', moved if moved else 'nothing')
"

# 3. Validación canónica
python .agent/agent_controller.py --validate --json --force

# 4. Verificar git limpio
git status --short

# 5. Sincronizar README/CHANGELOG del proyecto activo si el último ticket no quedó reflejado
# (ver sección 6 para comandos de calidad antes del commit)

# 6. Generar observaciones del ciclo cerrado, si hubo aprendizaje relevante
python scripts/session_close_observations.py --ticket WP-YYYY-NNN

# 7. Consolidar memoria persistente, si el ciclo genero observaciones
python scripts/memory_consolidate.py --apply --verbose
```

**Criterio de sesión cerrada:**
- `git status` vacío
- `--validate` sin errores
- Sin `PLAN_WP-*.md` / `AUDIT_WP-*.md` en raíz
- README `Current state` y CHANGELOG reflejan el último WP cerrado
- Memoria actualizada: `observations.jsonl` refleja el ciclo cerrado cuando hubo aprendizajes relevantes
