# Diseno del aviso preventivo de alta de memoria

Ticket: `WOT-2026-216d`

Estado de esta nota: diseno documental para `WOT-2026-216b` (H-HOOK).
Deliverable type: `documentation`.

## Procedencia y alcance

La evidencia de entrada y salida fue capturada el 2026-12-17 por una sesion
Claude Code real, ejecutada por un subagente en el puesto `im.subagentes`, en
un worktree propio y aislado. La instrumentacion temporal de una copia de
`.agent/hooks/claude_guard_entry.py` se retiro sin commit y el worktree de
captura quedo limpio. Esta nota fue redactada por el Builder Codex en el
puesto `im.builder` a partir de esa evidencia real.

Esta nota no prueba una alta de memoria. Fija el formato del aviso preventivo
y las decisiones que debe implementar H-HOOK. Un aviso preventivo no es
garantia de alta.

## 1. Evidencia de entrada: sobre PreToolUse medido

Se ejecutaron un `Write` y un `Edit` reales en una sesion Claude Code. Los
dos volcados conservaron estas claves del sobre, sin publicar aqui sus
valores:

| dump real | huella `sha256[:12]` | fecha | claves medidas |
| --- | --- | --- | --- |
| `probe_Write_20261217T234951_45776.json` | `e703a18d49a3` | 2026-12-17 | `session_id`, `cwd`, `tool_name=Write`, `transcript_path`, `tool_input.file_path` |
| `probe_Edit_20261217T234956_40688.json` | `6aa0370e3c4e` | 2026-12-17 | `session_id`, `cwd`, `tool_name=Edit`, `transcript_path`, `tool_input.file_path` |

La forma de `file_path` no es una suposicion de la nota: el hook nativo lee
`tool_input` y busca `file_path` o `path` en `.agent/hooks/native_post_tool_hook.py:54-56`.
El mismo hook declara que el payload real contiene `tool_name`, `tool_input` y
el resto del sobre en `.agent/hooks/native_post_tool_hook.py:40-43`.

El entorno medido en ambos volcados fue:

- `CLAUDE_CONFIG_DIR`: presente.
- `T3_THREAD_ID`: ausente.
- `FLIGHT_DIR`: ausente.
- `AGENT_PROJECT_ROOT`: ausente.

Solo se documenta presencia o ausencia de variables; no se transcriben sus
valores. Los volcados `f2_probe0_176e` no son la evidencia de este punto.

## 2. Evidencia de salida y canal de diseno

### Salida observada

Durante los `Write` y `Edit` reales no aparecio ningun canal visible de aviso:
solo se mostro la confirmacion estandar de exito de la herramienta. No se
observo `hookSpecificOutput.additionalContext` ni `systemMessage`. Esta es la
brecha medida que H-HOOK debe cerrar.

### Patron que debe usar H-HOOK

El patron de salida ya probado en este motor es un objeto JSON de
`PreToolUse` con `hookSpecificOutput.additionalContext` y retorno `exit 0`:

- `.agent/hooks/pretooluse_triaje_notice.py:346` emite la clave
  `hookSpecificOutput` y `:348` emite `additionalContext`.
- `.agent/hooks/pretooluse_bash_wait_guard.py:224` emite la clave
  `hookSpecificOutput` y `:226` emite `additionalContext`.

Por tanto, el aviso de H-HOOK debe ser informativo y fail-open: emitir ese
canal y mantener `exit 0`. No debe usar `deny`, `permissionDecision` ni
`exit 2`. `systemMessage` pertenece al arranque degradado de `SessionStart`,
no al aviso de escritura.

El entrypoint de guardia mantiene la resolucion de `guard_paths.py` en
`.agent/hooks/claude_guard_entry.py:74`; esa resolucion de seguridad es una
superficie distinta y no debe reutilizarse como canal de aviso de memoria.

## 3. Decision O1/O2/O3

**O1 adoptada.** Un Builder delegado captura la sesion real. En esta
ejecucion, la captura la hizo un subagente Claude Code real en `im.subagentes`
y la redaccion la hace el Builder Codex en `im.builder`.

**O2 descartada.** Requeriria una sobreescritura local no versionada y no
demostro que el IM pudiera ver el aviso.

**O3 descartada.** Los volcados `f2_probe0_176e` preexistentes no son de
`Write` ni `Edit`, y una CLI simulada solo demuestra `rc 0`, no visibilidad en
la sesion real.

## 4. Decision H-HOOK-01: herramientas cubiertas

H-HOOK cubrira las herramientas `Write`, `Edit` y `MultiEdit`. La captura
real de esta nota cubre `Write` y `Edit`; `MultiEdit` queda como caso de
implementacion que debe aplicar la misma normalizacion y el mismo recibo.

## 5. Decision H-HOOK-02: destinos de la observacion

H-HOOK intentara registrar el aviso en estos destinos, sin elevar ninguno a
prueba de alta:

1. Memoria privada de la sesion, resuelta con `CLAUDE_CONFIG_DIR` y la
   combinacion de `cwd` y `transcript_path`.
2. Archive portable.
3. `observations.jsonl` del motor y `observations.jsonl` del destino.

La ausencia de una variable del entorno no debe inventar un destino alterno ni
publicar valores del entorno en el aviso.

## 6. Decision H-HOOK-03: criterio unico del recibo

El recibo se comprobara **solo por presencia** en:

`<repo>/.agent/runtime/memory/receipts/<sha256[:16] de la ruta normalizada>.json`

El JSON presente debe contener el campo `file_path`. No se inferira el recibo
por un `rc 0`, por texto de consola, por un registro de sesion ni por la
existencia de otro archivo.

## 7. Decision H-HOOK-04: normalizacion de la ruta

La ruta se normalizara con `Path.resolve(strict=False)`. Una ruta relativa se
resolvera contra `cwd`; se resolveran symlinks; se contemplara `MultiEdit`; se
aceptara un archivo nuevo; y la ausencia de `file_path` se tratara como caso
sin recibo, sin fabricar una ruta. La clave `path` del sobre es el equivalente
documentado por `.agent/hooks/native_post_tool_hook.py:55-56`.

## 8. Decision H-HOOK-05: punto de extension para WOT-2026-216c

La comprobacion se concentrara en un unico punto `receipt_present(...)`.
WOT-2026-216c podra reemplazar ese punto por su comprobacion versionada sin
duplicar reglas de presencia en cada herramienta o destino.

## 9. Decision H-HOOK-06: fallo abierto y no bloqueo

Los errores de resolucion, escritura o lectura del aviso seran fail-open.
H-HOOK no emitira `deny`, `permissionDecision` ni `exit 2`; el resultado
preventivo es informativo y el `Write`, `Edit` o `MultiEdit` continua.

## 10. Limites declarados

`BRECHA_BASH`: esta nota no mide ni cubre el aviso de alta cuando la escritura
se realiza desde una herramienta o ruta Bash. Ese trabajo queda fuera de esta
evidencia y requiere su propia medicion.

| backend | cubierto por esta decision |
| --- | --- |
| Claude Code | Si, para `Write`, `Edit` y `MultiEdit` mediante H-HOOK |
| Kilo | No |
| OpenCode | No |
| Codex | No |

El alcance de esta nota se limita a Claude Code; no extrapola visibilidad ni
recepcion a Kilo, OpenCode o Codex. Limite literal: un aviso preventivo no es garantia de alta.

## 11. Dos fases del proceso

### Media sesion

Durante la media sesion el aviso puede alimentar solo la memoria privada
resuelta para esa sesion. No se promueve ni se escribe en destinos portables:
**NADA portable**.

### Cierre

En el cierre, el sidecar de WOT-2026-027j debe terminar con `rc 0` antes de
cualquier alta portable. La presencia del recibo preventivo no sustituye ese
sidecar ni autoriza por si misma la promocion al archive portable.

## 12. Citas re-verificadas en la base de este Builder

Las cuatro referencias fueron comprobadas en el HEAD de este worktree. Sus
huellas SHA-256[:12] son las mismas que las de la ficha: `891fbb34b2ef`,
`1549c16b4185`, `c8e3af341ec9` y `4cf47d64c07b`. La ficha es un snapshot
fechado; las lineas usadas aqui son las lineas actuales:

| archivo | linea actual | elemento citado |
| --- | ---: | --- |
| `.agent/hooks/pretooluse_triaje_notice.py` | 346, 348 | `hookSpecificOutput`, `additionalContext` |
| `.agent/hooks/pretooluse_bash_wait_guard.py` | 224, 226 | `hookSpecificOutput`, `additionalContext` |
| `.agent/hooks/native_post_tool_hook.py` | 54-56 | `tool_input`, `file_path`, `path` |
| `.agent/hooks/claude_guard_entry.py` | 74 | `resolve_guard_paths` |
