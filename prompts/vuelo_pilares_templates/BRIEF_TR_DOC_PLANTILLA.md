---
role: revisor
route_kind: vuelo
---
# BRIEF TR-DOC - alineación documental por cierre de vuelo

Esta plantilla se instancia una vez por cierre de perfil `vuelo`. El perfil
`ticket` está exento y recibe una sola línea en K. Este documento es un
prompt-hijo: para cada criterio remite a su prompt dueño y no sustituye el
canon operativo. La coordinación emisora entrega el brief a la celda TR y la
coordinación receptora decide la disposición; el TR solo lee y propone.

## 0. Convenciones

La lista cerrada de marcadores de instancia es:

`{{FECHA}}`, `{{VUELO}}`, `{{PIPELINE_ID}}`,
`{{LISTA_TICKETS_CERRADOS_DEL_PIPELINE}}`, `{{COORDINADORA_EMISORA}}`,
`{{COORDINADORA}}`, `{{SUPERVISORA}}`, `{{TR_ID}}`, `{{BACKEND_TRIADOR}}`,
`{{MODELO_TRIADOR}}`, `{{EFFORT}}`, `{{BACKEND_REVISOR}}`,
`{{MODELO_REVISOR}}`, `{{LENTE_1}}`, `{{LENTE_2}}`, `{{WORKTREE_PATH}}`,
`{{RAMA}}`, `{{MOTOR_BASE_SHA}}`, `{{MOTOR_HEAD_SHA}}`,
`{{DESTINO_BASE_SHA}}`, `{{DESTINO_HEAD_SHA}}`, `{{RUTA_SANDBOX_SALIDA}}`,
`{{RUTA_LEDGER_ROTACION}}`, `{{NIVEL_AUDITORIA}}`, `{{CORTE_FECHA_HORA}}`,
`{{PASADA}}`.

Todos los SHA son completos, de 40 caracteres, y todas las rutas de instancia
son absolutas y existen antes de emitir el brief. El preflight sustituye todos
los marcadores. En LIGERO, `{{LENTE_2}}` se sustituye por el literal `N/A`;
nunca se entrega un marcador sin instanciar.

Datos de esta instancia:

- Fecha y vuelo: `{{FECHA}}` / `{{VUELO}}`.
- Pipeline y tickets cerrados: `{{PIPELINE_ID}}` / `{{LISTA_TICKETS_CERRADOS_DEL_PIPELINE}}`.
- Emisora, receptora y supervisora: `{{COORDINADORA_EMISORA}}`, `{{COORDINADORA}}`, `{{SUPERVISORA}}`.
- TR y triador: `{{TR_ID}}`, `{{BACKEND_TRIADOR}}`, `{{MODELO_TRIADOR}}`, esfuerzo `{{EFFORT}}`.
- Revisor y lentes: `{{BACKEND_REVISOR}}`, `{{MODELO_REVISOR}}`, `{{LENTE_1}}`, `{{LENTE_2}}`.
- Motor de trabajo: `{{WORKTREE_PATH}}`, rama `{{RAMA}}`.
- Motor: `{{MOTOR_BASE_SHA}}` -> `{{MOTOR_HEAD_SHA}}`.
- Destino: `{{DESTINO_BASE_SHA}}` -> `{{DESTINO_HEAD_SHA}}`.
- Salida y ledger: `{{RUTA_SANDBOX_SALIDA}}` / `{{RUTA_LEDGER_ROTACION}}`.
- Nivel, pasada y corte: `{{NIVEL_AUDITORIA}}`, `{{PASADA}}`, `{{CORTE_FECHA_HORA}}`.

## 1. Propósito, disparo y remisiones

El TR-DOC audita si el corte del pipeline dejó documentación desalineada con
el estado real. Reutiliza los mecanismos de `prompts/doc_optimization.md`,
`prompts/audit_post_change_system_health.md`,
`prompts/audit_complete_motor_destination.md`,
`prompts/memory_upload.md` y la ficha 220a; no reimplementa sus criterios.

El disparo ocurre siempre en el cierre de perfil `vuelo`, con POST-S por
defecto. PRE-S se usa solo cuando se cumple una rama determinista de la tabla.
El informe no bloquea el push ni el estado CERRADO de N. Los cambios de motor
que resulten del informe entran en el pipeline siguiente; el TR no aplica
ningún diff.

<!-- TABLA: TABLA_PASADAS -->
| pasada | empieza | termina | puede producir |
|---|---|---|---|
| POST-S | tras el fin de S | en paralelo con PP, P y L2; no bloquea push ni CERRADO de N | M, D, V |
| PRE-S | antes de evaluar PS | antes de lanzar S | M-BLOQ, M |

<!-- TABLA: TABLA_DISPARADOR_PRE_S -->
| rama | condicion |
|---|---|
| 1 | El corte toca `CLAUDE.md`, `AGENTS.md`, `.claude/rules/` o el canon de pilares (`vuelo_pilares.md`). |
| 2 | Una ruta del corte está citada en esas superficies o en la columna mecanismo del canon de pilares (`vuelo_pilares.md`). |

La secuencia de PRE-S termina antes de lanzar S. Si la barrera vuelve a S con
el TR-DOC vivo, la coordinación espera a que termine o lo cancele antes de
relanzar S. La regla de concurrencia se remite por ruta a
`prompts/orchestrator_session_close_full_audit.md`; esta plantilla no copia su
redacción. El TR y su Revisor NUNCA invocan `run_pytest_safe.py` en ningun
nivel, incluyendo cualquier nivel de auditoría.

## 2. Nivel de auditoría

<!-- TABLA: TABLA_NIVELES -->
| nivel | fases | rotacion | lentes | se activa cuando |
|---|---|---|---|---|
| LIGERO | 1-2 | no | 1 | por defecto |
| COMPLETO | 1-5 | si | 2 | toca `MANIFEST.*`, `AGENTS.md`, `CLAUDE.md`, el canon de pilares, dos o mas capas (motor/destino/integracion), o es `ultimo-pipeline-del-vuelo` |

LIGERO audita el delta en Fases 1-2, no rota superficies y usa una lente;
`{{LENTE_2}}` ya se instancia como `N/A`. COMPLETO ejecuta las cinco fases,
rota una superficie con el ledger persistente en `{{RUTA_LEDGER_ROTACION}}`
(nunca dentro de `{{RUTA_SANDBOX_SALIDA}}`) y usa dos lentes de backend
distinto. Cuando COMPLETO se activa por ser el último pipeline del vuelo, la
coordinación debe declarar el motivo literal `ultimo-pipeline-del-vuelo`.

## 3. Mapa de ocho superficies, solo lectura

La tabla es el inventario ejecutable del TR. Las lecturas se hacen sobre el SHA
de S y se remite cada criterio a su dueño. Durante la auditoría están prohibidos
`--generate`, `--apply`, `--yes`, `--publish-index` y `--sync` sin
`--dry-run`. También están prohibidos `destination_context.py --bootstrap`,
`agent_controller --validate` sin `--no-heal` y cualquier hook `host-setup.*`.
La forma operativa de esa prohibición es: `agent_controller --validate sin --no-heal`.

<!-- TABLA: TABLA_SUPERFICIES -->
| superficie | comando |
|---|---|
| 1 Cúspide | lectura manual: `git show <sha>:AGENTS.md` / `git show <sha>:CLAUDE.md`; comparación contra gates de `doc_optimization.md` |
| 2 Canon | VIGENCIA de menciones de mecanismos cambiados en el universo de la ficha 220a mediante `git grep`; `python scripts/discover_skills.py --check-contract` |
| 3 Arranque | lectura manual de `prompts/orchestrator_session_bootstrap.md` y `.agent/rules/common/arranque_coordinadora_agnostica.md`; una vez por documento: `python scripts/check_document_self_contradiction.py <documento>` |
| 4 Pilares | `python scripts/flight/check_pilares_views_fresh.py --check --project-root <destino>` |
| 5 Memorias | `python scripts/check_memory_health.py --project-root <destino> --motor-root <motor>`; schema: `python scripts/validate_observations.py --strict --file <ruta ABSOLUTA>` |
| 6 Integración | `python scripts/check_motor_destination_integration.py --project-root <destino> --motor-root <motor>`; en COMPLETO añadir `--audit-publication` |
| 7 Transmisión | `python scripts/check_distribution_boundary.py --motor-root <motor>`; `--skill-citations` es opcional |
| 8 Estado de proyecto | lectura manual de `PROJECT.md` y `CHANGELOG.md` |

Un comando sin modo de solo lectura se declara NO VERIFICABLE y no se ejecuta
en modo mutador. La Fase 2 informa CONFORME, DRIFT o NO VERIFICABLE con cita
ruta:línea y código de salida cuando exista.

## 4. Fases de ejecución

1. **Inventario del delta.** Enumera `{{LISTA_TICKETS_CERRADOS_DEL_PIPELINE}}`,
   separa `repo_motor` y `repo_destino` por autoridad de entrega, y clasifica
   cada ruta de ambos pares BASE/HEAD contra las ocho superficies. En COMPLETO
   añade exactamente una superficie elegida por rotación: lee el ledger
   persistente de `{{RUTA_LEDGER_ROTACION}}`, elige la que lleve más tiempo sin
   auditar y hace append de `{pipeline_id, superficie, fecha}`. En LIGERO no
   hay rotación.
2. **Auditoría por superficie.** Ejecuta exclusivamente el comando de la tabla
   para cada superficie en alcance. Declara el veredicto y evidencia desde los
   blobs del SHA auditado, no desde un árbol distinto.
3. **Propuestas en sandbox.** Para cada DRIFT confirmado redacta el diff
   mínimo únicamente bajo `{{RUTA_SANDBOX_SALIDA}}`, fuera del motor, destino y
   `privada/`. No aplica diffs al árbol real.
4. **Verificación por superficie.** Para pilares y memorias reejecuta el guard
   de solo lectura sobre la copia parcheada. Para integración y transmisión
   declara si el guard acepta el sandbox; si no, marca NO VERIFICABLE EN
   SANDBOX. Para cúspide, canon, arranque y estado de proyecto relee el diff
   contra el documento real y declara la alternativa. Toda propuesta debe tener
   una fila de verificación ejecutada o una alternativa explícita.
5. **Entrega.** Produce el informe, sidecars y `LISTO_{{TR_ID}}.md` en la
   salida del TR, con handoff explícito a `{{COORDINADORA}}`.

## 5. Clases y disposición

<!-- TABLA: TABLA_CLASES -->
| clase | superficie | cuando se aplica | quien |
|---|---|---|---|
| M | motor | pipeline siguiente | celda IM del pipeline siguiente |
| M-BLOQ | motor | solo desde PRE-S, antes de PS | coordinación, como vuelta atrás |
| D | destino versionado | tras push del destino o en pipeline siguiente | coordinación |
| V | vuelo sin versionar | cuando quiera la coordinadora | coordinación |

M crea un ticket hijo por superficie; M-BLOQ solo nace desde PRE-S y antes de
PS. D espera al push del destino o al pipeline siguiente. V no requiere versión.
El TR nunca aplica una disposición. El diseño objetivo de cableado es la hija
239e-DOC, criterio (g) de la retro P13, pero en esta plantilla queda como
propuesta y no como invocación vigente.

## 6. Salidas y sidecars

El informe principal se llama `INFORME_DOC_{{PIPELINE_ID}}.md`. El sidecar de
hallazgos se llama `informe_doc_{{PIPELINE_ID}}.json` y tiene exactamente este
esquema de diez claves. Los SHA son de 40 caracteres, la fecha usa ISO-8601 con
zona, `superficie` está entre 1 y 8, y `disposicion` puede ser nula.

EJEMPLO_SIDECAR_TR_DOC
```json
{
  "pipeline_id": "220a",
  "pasada": "POST-S",
  "nivel": "LIGERO",
  "motor_sha": "8eb7fda063da14062e6a2088dffac21d7df89dfc",
  "destino_sha": "f7c7dd42a2b2c3d4e5f60718293a4b5c6d7e8f9a",
  "started_at": "2026-11-28T22:45:00+01:00",
  "finished_at": "2026-11-28T22:52:00+01:00",
  "informe": "INFORME_DOC_220a.md",
  "informe_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "hallazgos": [
    {
      "id": "DOC-220a-1",
      "superficie": 5,
      "clase": "D",
      "disposicion": null
    }
  ]
}
```

En COMPLETO se produce además un sidecar de lentes con el formato del
validador existente. En LIGERO hay una sola lente y este sidecar no se valida
con el validador de dos lentes.

EJEMPLO_LENTES_COMPLETO
```json
{
  "ticket": "220a",
  "lentes": [
    {
      "backend": "codex",
      "verdict": "APPROVE",
      "hallazgos": [
        {"texto": "El inventario conserva las ocho superficies", "evidence": "exit 0"}
      ]
    },
    {
      "backend": "claude",
      "verdict": "APPROVE",
      "hallazgos": [
        {"texto": "La fila de pilares usa modo de lectura", "evidence": "scripts/flight/check_pilares_views_fresh.py:42"}
      ]
    }
  ]
}
```

La entrega incluye `LISTO_{{TR_ID}}.md` y la línea HANDOFF. La retirada se
propone si 10 cierres de perfil vuelo consecutivos no producen un hallazgo con
disposición aplicada.

CRITERIO_RETIRADA: proponer retirada si 10 cierres de perfil vuelo consecutivos no producen un hallazgo con disposición aplicada.

## 7. Celda, escritura y medición diferida

La celda estándar es P35 triador más Revisor; P33/P34 aporta una lente en
LIGERO y dos lentes de familia distinta en COMPLETO. Toda escritura del TR
queda en `{{RUTA_SANDBOX_SALIDA}}`, salvo el append del ledger COMPLETO en
`{{RUTA_LEDGER_ROTACION}}`; ninguna de las dos rutas está dentro de `privada/`.

`d-80: DIFERIDO hasta la primera corrida real`: en esa corrida se miden la
duración del triador, tokens si el backend los entrega, RAM libre al empezar y
la tasa de falsos negativos del git grep de VIGENCIA frente a una muestra
declarada. Si un dato no se puede medir, queda registrado como NO MEDIDO con
motivo; no es un criterio cerrado de este ticket.

### FORMATO_LISTO

FORMATO_LISTO
```text
Pipeline: {{PIPELINE_ID}}
Nivel: {{NIVEL_AUDITORIA}}
Pasada: {{PASADA}}
HEADs auditados: motor {{MOTOR_HEAD_SHA}}, destino {{DESTINO_HEAD_SHA}}
Preflight de marcadores: 0 marcadores sin instanciar
Por superficie: <superficie> -> <CONFORME|DRIFT|NO VERIFICABLE> -> <evidencia>
Diffs propuestos: <ruta sandbox> -> <sha256> -> <superficie> -> <Fase 4>
HANDOFF a {{COORDINADORA}}: <responsable, ticket o lote y criterio>
Lentes: {{LENTE_1}}, {{LENTE_2}}
```
