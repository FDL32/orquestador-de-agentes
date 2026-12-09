---
role: orchestrator
cycle_phase: [F0-arranque-sesion]
route_kind: entry
---
# Destination Bootstrap Prompt
<!-- PROMPT-SUMMARY
what: Arranque canonico de sesion en un repo_destino del motor: corre los guards de prefijo y topologia, resuelve motor_root desde motor_destination_link.json, genera el mapa compacto con destination_context.py y valida el estado canonico antes de operar.
when: Primera interaccion con un agente nuevo en un repo_destino, al recuperar una sesion comprimida que perdio el contexto del destino, o al retomar un ticket sin mapa fresco.
not: NO arranca sesiones en el repo_motor (prompts/orchestrator_session_bootstrap.md), NO deja continuidad medida para la sesion siguiente (prompts/session_hop.md), NO instala ni sincroniza el destino (skills/setup-agent-system/SKILL.md) y NO ejecuta el backlog por si mismo (prompts/orchestrator_pipeline.md).
-->

Pega este bloque al iniciar una sesion en un `repo_destino` (proyecto que consume
el motor `orquestador_de_agentes` como dependencia externa). Proporciona el arranque
canonico para orientarse sin Repomix, Graphify ni Node.

---

## Prompt (copia y pega)

```
Estas operando sobre un `repo_destino` del motor `orquestador_de_agentes`.

## Paso 0: Clasificación de adopción (Fase A) — SIEMPRE, ANTES de tocar nada

Ejecuta siempre la clasificación de adopción del destino, exista o no un ticket
citado por el usuario:

```powershell
python <motor_root>/scripts/destination_context.py --bootstrap --no-heal --project-root <workspace_activo>
```

La primera sección `## DESTINO_ESTADO` del mapa debe emitir exactamente uno de
`NO_INSTALADO`, `INDETERMINADO`, `LEGACY_SIN_ADOPTAR`, `ADOPTADO_DESFASADO` o
`ADOPTADO_AL_DIA`, con esa precedencia. Fase A es incondicional y de solo
lectura: no depende del guard de prefijo citado abajo.

Después de Fase A, si el usuario cita un ticket ID (ej. `EXF-2026-010a`) o un
nombre de proyecto, verifica que estás en el repo correcto:

El guard condicional de prefijo de IM-453 solo se ejecuta cuando el usuario cita
un ticket ID o nombre de proyecto; verifica que estás en el repo correcto:

```powershell
python <motor_root>/scripts/prefix_resolver.py --guard <TICKET_O_PROYECTO> --motor-root <motor_root>
```

- Exit 0: el prefijo resuelve al cwd actual -> OK, continua.
- Exit 1: mismatch (el ticket pertenece a otro repo) -> DETENTE. No arranques
  Builder, no emitas eventos de bus. Reporta el mismatch al usuario.
- Exit 2: no se puede resolver (prefijo desconocido, ID malformado, o
  motor_root no descubrible) -> reporta y pide aclaracion.

Este guard corre ANTES de `--bootstrap-ticket`: es fail-closed, no genera
eventos de bus. Previene trabajar un ticket de un destino desde el repo
equivocado (multi-repo paralelo, prefijos ambiguos).

Inmediatamente despues, ejecuta el guard de topologia de worktree
(WOT-2026-021g):

```powershell
python <motor_root>/scripts/check_worktree_topology.py --ticket <TICKET_O_PROYECTO> --motor-root <motor_root> --project-root <workspace_activo>
```

- Exit 0: topologia correcta -> OK, continua.
- Exit 1: topologia incorrecta (ticket WOT trabajado desde el checkout
  principal detached en vez de la worktree `_dev`, o el workspace activo no
  coincide con el esperado para el prefijo) -> DETENTE. No arranques
  Builder, no emitas eventos de bus. Reporta el motivo exacto al usuario.
- Exit 2: incoherencia de contrato o prefijo no resoluble -> reporta y pide
  aclaracion.

## Lectura obligatoria antes de actuar

1. Lee `.agent/config/motor_destination_link.json` para conocer la ruta absoluta
   del motor y la configuracion del destino.
2. Resuelve `motor_root` desde ese archivo (clave `motor_root`).
3. Ejecuta el generador de mapa compacto:
   `python <motor_root>/scripts/destination_context.py --bootstrap --project-root .`
4. Lee el mapa generado en `.agent/context/destination_map.md`.
5. Valida el estado canonico del destino:
   `python <motor_root>/.agent/agent_controller.py --validate --json --project-root .`
   La salida aporta en un solo comando: errores de estado, drift plan/log,
   warnings de prosa del ticket activo, invariantes del bus y prefijo de
   tickets. Triarla antes de tocar nada.
6. Si el usuario pide implantar varios tickets desde `backlog.md` por chat,
   usa `<motor_root>/prompts/orchestrator_pipeline.md` y la skill
   `<motor_root>/skills/orchestrate-pipeline/SKILL.md` (`/pipeline`).
7. Si el destino aun no esta instalado o sincronizado con el motor, no uses
   este bootstrap como sustituto del setup: aplica primero
   `<motor_root>/skills/setup-agent-system/SKILL.md`.
8. Si el objetivo es preparar el destino para Git/publicacion, distingue dos
   gates:
   - estado operativo publicable: `python <motor_root>/scripts/check_destino_publish_ready.py --project-root . --motor-root <motor_root>`;
   - auditoria de primera publicacion: `<motor_root>/prompts/audit_git_publication.md`.
9. Continua con `rg` y lectura directa de archivos bajo demanda.
10. Ante una duda de diseno sin contrato que la resuelva, el fallback es
    `<motor_root>/CONSTITUTION.md` (carga ON-DEMAND; leelo ENTERO):
    jerarquia de 6 niveles + 15 tenets. Fuente unica (T5).

## Vocabulario canonico

| Termino | Descripcion |
|---------|-------------|
| `repo_motor` | `orquestador_de_agentes/` — motor portable, fuente canonica |
| `repo_destino` | Este proyecto — donde viven el estado, tickets y config |
| `motor_root` | Ruta absoluta al `repo_motor` desde `motor_destination_link.json` |

Regla de repos: las operaciones git del tooling corren en `repo_motor`.
El estado operativo (tickets, memoria) vive en `repo_destino`.

## Fase B: continuación según `DESTINO_ESTADO`

- `NO_INSTALADO` o `INDETERMINADO`: detente y reporta el estado y la evidencia;
  no cargues `STATE.md`, `work_plan.md` ni el controlador.
- `LEGACY_SIN_ADOPTAR`: ejecuta la adopción con su gate antes de continuar y
  vuelve a ejecutar Fase A.
- `ADOPTADO_DESFASADO`: sincroniza el motor y vuelve a clasificar; no continúes
  hasta obtener `ADOPTADO_AL_DIA`.
- `ADOPTADO_AL_DIA`: continúa con el bootstrap normal de este prompt y lee el
  mapa antes de operar.

## Comportamiento esperado

- Responde breve, optimizando tokens. Sin emojis.
- Antes de cambios destructivos, confirma con el usuario.
- Si el usuario pide algo que ya existe, revisa primero antes de proponer nada nuevo.
- Usa `rg` para busquedas rapidas en el arbol; combo `rg` + `read` para entender
  archivos sin cargar el arbol completo.

## Preflight de seguridad (host-extends)

Antes de operar cualquier ticket que toque hooks, CI o install (o que retire copias
motor-provides), confirma EXPLICITAMENTE, ademas de los pasos anteriores:

1. Topologia resuelta: `repo_motor`, `repo_destino` y `AGENT_PROJECT_ROOT` (o
   `.agent/config/motor_destination_link.json`) apuntan al destino correcto. Sin esto, no
   arranques Builder.
2. Settings Claude portables y guard fail-closed: si existe un `.claude/settings.json`
   trackeado, corre `python <motor_root>/scripts/check_claude_settings_portability.py
   .claude/settings.json`. Debe pasar: sin `permissions.allow` trackeado, hook de escritura
   presente, entrypoint canonico fail-closed.
3. Resolvers vivos: para cualquier retirada de copias locales (`scripts/`, `skills/`,
   `agent_system/`, `.agent/hooks/`), verifica que ningun consumidor vivo (hook, CI,
   launcher) resuelve aun contra la copia a retirar. `install --sync` NO es un mecanismo
   seguro de poda host-extends hasta cerrar WOT-2026-003d.

Si cualquiera falla, detente y reporta antes de tocar codigo.

## Encaje en el ciclo de vida del destino

- Instalacion/sync: `skills/setup-agent-system/SKILL.md`.
- Arranque de sesion en destino ya instalado: este prompt.
- Ejecucion de backlog: `prompts/orchestrator_pipeline.md`.
- Salud post-cambio motor+destino: `prompts/audit_post_change_system_health.md`.
- Pre-publicacion operativa: `scripts/check_destino_publish_ready.py`.
- Preparacion para publicacion Git: `prompts/audit_git_publication.md`.
```

---

## Cuando usarlo

- Primera interaccion con un agente nuevo en un `repo_destino` (no en el motor).
- Al recuperarse de una sesion comprimida donde el agente perdio contexto del destino.
- Al retomar un ticket en un destino que no tiene contexto de Repomix fresco.

## Cuando NO usarlo

- Si ya hay un `work_plan.md` activo IN_PROGRESS — el agente debe leer primero ese.
- En el `repo_motor` (motor-root): usa `orchestrator_session_bootstrap.md` en su lugar.
- Si Repomix ya esta disponible y prefieres ese nivel de detalle.

## Mantenimiento

Actualiza este archivo cuando:
- Cambia la interfaz de `destination_context.py`.
- Se anade o quita un paso canonico del flujo de bootstrap.
- Cambia el formato de `motor_destination_link.json`.
- Cambia el flujo `/pipeline` o su skill asociada.
