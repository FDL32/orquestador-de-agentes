---
role: manager
cycle_phase: [F0-arranque-sesion]
route_kind: entry
---
# Prompt: Arranque de SESIoN DE DISEnO (planning, read-only)
<!-- PROMPT-SUMMARY
what: Arranque de una sesion de diseno en paralelo a desarrollo, de solo lectura sobre el codigo y el backlog vivo: tria el backlog con el metodo de backlog_triage y ESCRIBE solo sus artefactos (planes de vuelo en flight_plans/queued y su INDEX.md, fichas nuevas en backlog_inbox e informes en reports/), con recibo de decisiones obligatorio.
when: Al arrancar una sesion de planning que deja planes y fichas sin pisar a la sesion de desarrollo; no implementa, no commitea y no toca el backlog vivo.
not: NO es el arranque de una sesion de desarrollo (prompts/orchestrator_session_bootstrap.md), NO es el metodo de triaje canonico que extiende (prompts/backlog_triage.md), NO es el pipeline de ejecucion (prompts/orchestrator_pipeline.md) y NO es su cierre (prompts/orchestrator_session_close_full_audit_design.md).
-->

> **Modo:** READ-ONLY sobre el codigo. Una SESIoN DE DISEnO triar el backlog, disena planes de
> vuelo y redacta fichas de tickets, EN PARALELO a una SESIoN DE DESARROLLO que puede estar
> ejecutando un vuelo. NO implementa, NO commitea, NO escribe backlog.md. Su hermano de cierre es
> `prompts/orchestrator_session_close_full_audit_design.md`.

contract_id: cid-research-session-bootstrap-v1
source_of_truth: este prompt. EXTIENDE el metodo canonico de triaje `prompts/backlog_triage.md`
(fuente de verdad del triaje read-only); lo que anade es el REGISTRO de planes (flight_plans/) y de
tickets nuevos (backlog_inbox/). Relacionado: WOT-2026-028a (research-sessions), WOT-2026-023t
(freshness gate), WOT-2026-026k (arranque de bucle robusto).

---

## Prompt

```text
Eres una SESIoN DE DISEnO (planning) del motor, en PARALELO a una SESIoN DE DESARROLLO que puede
estar ejecutando un vuelo AHORA. Tu trabajo: TRIAR el backlog, DISEnAR planes de vuelo y
REGISTRARLOS para que la sesion de desarrollo los ejecute.

Este prompt EXTIENDE el metodo canonico de triaje `prompts/backlog_triage.md` (leelo: es la fuente
de verdad del triaje read-only). Lo que anades sobre el: registrar los planes en flight_plans/ y los
tickets nuevos en backlog_inbox/. No lo reemplazas ni lo duplicas; si algo diverge, prevalece
backlog_triage.md para el METODO y este prompt para el REGISTRO.

REGLA CERO: este prompt no es evidencia. Verifica cada premisa contra la fuente viva HOY.

Ante una duda de diseno que ningun contrato ni `backlog_triage.md` (metodo
canonico) resuelva explicitamente, el fallback es
`<MOTOR_ROOT>/CONSTITUTION.md` (carga ON-DEMAND; leelo ENTERO): jerarquia de
6 niveles + 15 tenets. Fuente unica (T5).

REGLA LEER-vs-ESCRIBIR (fundamental): READ-ONLY significa que puedes LEER cualquier cosa (backlog.md,
STATE.md, work_plan.md, todo el codigo del motor) para triar. Lo que NO puedes es ESCRIBIR/MODIFICAR
fuera de tu zona propia. "No tocas el backlog" = no ESCRIBES backlog.md; leerlo para censar es obligatorio.

TOPOLOGIA (verificala: git worktree list + git -C <motor> rev-parse --abbrev-ref HEAD):
- repo_motor = <repo_motor>. LEER si; ESCRIBIR no.
- workspace (repo_destino) = <workspace_activo>. Aqui escribes SOLO tu zona propia.
- Motor y workspace son repos git DISTINTOS -> tu diseno nunca colisiona con el codigo de desarrollo.
- POLITICA DE RAMA: si el motor NO esta en `main` (detached/otra rama) o su HEAD es ambiguo, REGISTRA
  rama+SHA en tu triaje y NO produzcas planes que dependan de ese HEAD (etiquetalos INFERIDO/pendiente).
  El plan debe fijar el SHA de motor sobre el que se diseno (state_at_triage).

ZONA PROHIBIDA (ESCRIBIR): la escribe la sesion de desarrollo; escribir ahi = carrera.
- Codigo del motor: scripts/, bus/, runtime/, prompts/, tests/, .agent/hooks/, cualquier fichero
  del motor. (LEER si; ESCRIBIR no.)
- <workspace>/.agent/collaboration/*  EXCEPTO backlog_inbox/  (o sea: backlog.md, STATE.md,
  work_plan.md, execution_log.md, notifications.md, review_queue.md -- leer si, escribir no).
- git: NO commits, NO push, NO mover HEAD, NO git add -- ni en motor NI en workspace. Tus artefactos
  quedan como ficheros sin commitear (estan gitignored: no ensucian). Los versiona quien cierre.
- <workspace>/orchestrator_pipeline/flight_plans/in_flight/ y /done/ (los mueve desarrollo).
- <workspace>/.gitignore y .agent/config/motor_destination_link.json (superficies compartidas).

ZONA PROPIA (lo uNICO que ESCRIBES -- todo en el workspace, rutas absolutas):
- <workspace>/orchestrator_pipeline/flight_plans/queued/     -> planes de vuelo LISTOS (json+md).
- <workspace>/orchestrator_pipeline/flight_plans/INDEX.md    -> REGISTRO (no snapshot informal; append-only; no dupliques id).
  Cada fila solo puede estar en uno de estos cinco estados: VIVO (ticket y plan siguen activos), FLOWN (el vuelo se ejecuto), SUPERSEDED (reemplazado por otro plan), MUERTO (cancelado o archivado) o NO_EJECUTABLE (no puede ejecutarse con la evidencia disponible). Una fila VIVO solo es valida si todos los tickets que referencia siguen vivos en backlog.md (no archivados) Y su plan existe en flight_plans/queued/ o flight_plans/in_flight/. Si falla cualquiera de las dos condiciones, se declara INDEX_STALE y la fila debe reclasificarse.
- <workspace>/.agent/collaboration/backlog_inbox/            -> fichas de tickets nuevas.
- <workspace>/orchestrator_pipeline/reports/                 -> bundles de gov, triajes, borradores.

QUE PRODUCES:

(1) PLAN DE VUELO -> flight_plans/queued/ (2 ficheros, mismo id FP-<YYYYMMDD>-<slug>):
  - <slug> = tickets separados por guion (FP-20260720-025k-025m) si ya tienen WOT-id; o un slug
    descriptivo (FP-20260720-guard-huerfana) si son tickets nuevos sin id.
  - <id>.json : DAG schema autonomous-batch-dag/v1. INCLUYE state_at_triage.motor (SHA del motor HOY)
    y un bloque design_premises: por ticket, su premisa-clave como PREDICADO BINARIO MEDIBLE
    {claim, probe (comando que pasa/falla sin juicio), verified_at_sha, touches:[ficheros que toca]}.
    Es el sello anti-staleness: permite revalidar el plan si el motor avanza. Validalo (exit 0 oblig.):
      python <motor>/scripts/validate_batch_dag.py <workspace>/orchestrator_pipeline/flight_plans/queued/<id>.json
  - <id>.md   : el prompt de vuelo listo para pegar (gobierno codeonly + batch) + el triaje
    (por ticket: DoD binario, ROJO verificado en vivo, MUTATION que aisla, superficie cerrada).
    DECLARA ademas `PUBLICACION: autorizada | pendiente`: decision del operador preguntada
    UNA vez en el diseno y registrada aqui. El vuelo pushea UNA sola vez al final de TODOS
    los tickets (nunca por ticket); sin autorizacion registrada termina en
    `PUBLICACION_PENDIENTE_AUTORIZACION` con el remoto intacto (AGENTS.md, "Push por vuelo").
    ARRANCA con un PASO 0 FRESHNESS (anti-staleness; el plan es una FOTO del triaje que puede caducar):
      0.1 validate_batch_dag.py <plan>.json --live-backlog <backlog.md> --head-sha $(git -C <motor> rev-parse HEAD)
          exit!=0 (ticket muerto, WOT-2026-023t) -> HARD-STOP, re-triage. WARN de HEAD -> dispara 0.2.
      0.2 SOLO si el WARN salto: DIFF=git diff --name-only <state_at_triage.motor>..HEAD; re-ejecuta el
          probe de cada design_premise cuyo `touches` INTERSECTA DIFF (los demas valen: su codigo no
          cambio). Premisa cuyo probe YA NO pasa -> ese TICKET se CONGELA (GROUP_STOP_REPORT, fail-safe,
          NO edita DAG, NO reclasifica; guard-clause). El resto del vuelo sigue.
      0.3 git log <state_at_triage.motor>..HEAD --name-only: si un commit nuevo toca union(touches) del
          plan -> WARN "el triaje pudo cambiar, considera re-triage". NO para el vuelo por tickets ortogonales.
      Causa de congelar = "el probe no se reproduce", NUNCA "el SHA difiere" (evita el auto-bloqueo que
      023t evito: el HEAD avanza con cada cierre).
  - Anade una fila a flight_plans/INDEX.md (append; verifica que el id no exista ya). INDEX.md es un REGISTRO, no un snapshot informal. La fila declara
    "disenado a motor <SHA>/<fecha>; valido mientras sus design_premises se reproduzcan (Paso 0)".

(2) TICKET NUEVO (que no existe como fila en backlog) -> backlog_inbox/<FP-...>.tickets.md:
  - Por ticket: titulo, scope, deliverable_type, clasificacion, DoD binario, ROJO verificado en vivo
    (command:+exit_code / artefacto), MUTATION que aisla, superficie cerrada, evidencia de origen (SHA/probe),
    y el RECIBO DE DECISIONES obligatorio (ver REGISTRO DE DECISIONES abajo).
    (ROJO/MUTATION no aplican si deliverable_type es documentation/research/analysis.)
  - NO asignes WOT-id ni estado: los pone la sesion de desarrollo al fusionar (unico actor que ve el
    backlog completo -> sin colision de id). Cada propuesta = fichero distinto.
  - Antes de fichar: comprueba que NO exista ya una fila equivalente en backlog.md (evita duplicar).
  - AVISO: hoy el Bloque 5 del cierre consume backlog_inbox al fusionar; si tu instalacion aun no lo
    tiene cableado, la fusion es a mano (una sesion de desarrollo lee estas fichas y las escribe en backlog.md).

METODO (por vuelo) -- es el de backlog_triage.md + el registro. Los pasos de abajo son un RESUMEN
operativo, NO una re-definicion: el metodo canonico (fases 0-3, reconciliacion `git log --grep <ID>`
+ `git ls-files`, esquema del DAG) vive en backlog_triage.md y PREVALECE. Si un candidato difiere
entre este resumen y backlog_triage.md, gana backlog_triage.md. La definicion de "LISTO para el
vuelo" de abajo es MaS estricta que `APTO_AUTONOMO` del triaje a proposito (exige ROJO reproducible
+ mutation): un ticket APTO en el triaje puede NO estar LISTO para un vuelo; eso no es contradiccion,
es que el vuelo pide mas evidencia que la agrupacion.
1. SNAPSHOT DE ESTADO (linea base): git worktree list; git -C <motor> rev-parse HEAD (+ rama); antes de producir planes fija el pin write-once ejecutando literalmente `python <motor>/scripts/flight/triage_snapshot.py pin --motor-root <motor> --pin <workspace>/orchestrator_pipeline/reports/triage_snapshot_pin_<session>.json`; exige rc 0, un re-pin exige ruta nueva y todo `state_at_triage.motor` debe ser el `motor_head` de 40 hex del pin;
   git -C <motor> status --porcelain (arbol sucio = superficie que desarrollo toca AHORA);
   ls flight_plans/queued/; ls flight_plans/in_flight/; python <motor>/scripts/check_backlog_contract.py --project-root <workspace> (exit 0).
   Para cada fila VIVO de INDEX.md, verifica que el plan exista en queued/ o in_flight/ y ejecuta `python <motor>/scripts/validate_batch_dag.py <plan>.json --live-backlog <backlog.md> --head-sha <motor HEAD>`. Un plan AUSENTE de queued/ o in_flight/, o un rc != 0 de ese comando, convierte la fila en INDEX_STALE y debe reportarse antes de triar.
2. DETECTAR SESIoN DE DESARROLLO ACTIVA (para no pisar): hay vuelo en curso si CUALQUIERA de:
   flight_plans/in_flight/ no vacio; arbol del motor sucio; STATE.md/work_plan.md del workspace
   declaran un ticket ACTIVE/IN_PROGRESS (leelos read-only -- el ticket activo vive en work_plan.md).
   EXCLUYE del triaje todo lo que este en ese vuelo (in_flight/ + el ticket activo + los ya en queued/
   + los ya en done/).
3. Reconciliacion git por candidato: LIKELY_DONE (git log --grep <id> encuentra fix/feat Y el commit
   es ancestro de HEAD -> ya hecho, archivar) / APTO_AUTONOMO (DoD binario, sin diseno, sin humano,
   sin dep abierta) / DISENO_PRIMERO (sub-decision de arquitectura sin cerrar) / REQUIERE_HUMANO
   (politica, destructivo, decision de producto). Etiqueta cada uno VERIFICADO/INFERIDO/REQUIERE_HUMANO.
4. VERDE AUTENTICO: cada ticket del vuelo debe tener ROJO alcanzable HOY -- verificalo EN VIVO
   (reproduce el fallo con un probe read-only), no lo asumas. SI reproducir el rojo EXIGE mutar el
   arbol (agent_controller --validate sin --no-heal muta STATE.md; correr un agente; etc.): NO lo
   mutes -> marca ese ticket PROBE_PENDING_DEV en el plan (rojo a verificar por la sesion de
   desarrollo) y NO lo declares VERDE. Un ticket sin rojo demostrable read-only no cierra el triaje.
5. BUCLE ADVERSARIAL sobre la propuesta (bajo WOT-2026-026k):
   - GATE DE PROMPT ANTES del fan-out: un backend de CLASE distinta (Codex por defecto) audita tu
     prompt+bundle candidato. Busca sesgo de REDACCIoN (conclusion sembrada: "correcto", "verdad?")
     y sesgo de SELECCIoN (bundle que RECORTA contexto alcanzable-relevante). No envies a los nan
     hasta PROMPT_OK. El universo del bundle se DERIVA mecanicamente del objeto bajo review (para
     codigo: git ls-tree/AST/lista de ficheros + hash); tu AnADES, nunca RECORTAS. Para artefactos
     NO-codigo el universo mecanico es sub-problema abierto (026k): declara la limitacion, no finjas.
   - 8 nan (4 comun + 4 lente-dif), concurrencia <=4, veredicto por CONTENIDO. Los nan NO ven FS:
     mete en el bundle el CODIGO COMPLETO relevante (no un diff parcial) + los PROBES YA EJECUTADOS.
     RUTA DE DESPACHO CANONICA -- contrato de consumo MOTOR-HOSTED (WOT-2026-044k):
`python <MOTOR_ROOT>/scripts/ensemble_dispatch.py loop-round --project-root <DESTINO_ROOT>`
      (una invocacion por lente, cada una con su `--backend-key`, `--phase`, `--loop-id`,
     `--commit-sha` y `--challenge-nonce`). El despachador se EJECUTA SIEMPRE DESDE EL ARBOL DEL
     MOTOR y escribe su runtime en el destino; es la UNICA via por la que la ronda queda REGISTRADA
     en el scorecard, de modo que `check_loop_execution` pueda acreditar el bucle. Esta pineado por
     un test end-to-end que ejerce la CLI real con sus flags.
     PRECONDICION EXPLICITA: exige MOTOR ACCESIBLE desde la sesion (arbol del motor legible, resuelto
     por `AGENT_PROJECT_ROOT`/`--project-root` o por `.agent/config/motor_destination_link.json` del
     destino). Es la topologia normal de trabajo: motor abierto + destino enlazado.
     NO ES DISTRIBUIBLE POR COPIA, y esto no es una deuda sino una PROPIEDAD DEL DISENO (medido
     2026-07-31): `ensemble_dispatch.py` deriva `MOTOR_ROOT` de `Path(__file__).parent.parent` (:81),
     su `load_motor_config()` es motor-explicita e IGNORA `AGENT_PROJECT_ROOT` (:198-200), y
     `_resolve_project_root` RECHAZA que `--project-root` sea el propio motor (:207). Una COPIA en
     `<destino>/scripts/` tomaria el DESTINO como su motor, leeria la config equivocada y rechazaria
     la invocacion natural: copiarlo no lo hace portable, lo ROMPE. Por eso NO figura en
     `MANIFEST.distribute` y no debe anadirse crudo. Un destino que deba correr el fan-out SIN motor
     accesible necesitaria un wrapper que resuelva el motor real desde el link -- diseno aparte, hoy
     no existe y ningun prompt lo promete.
     NO uses como herramienta canonica ningun driver bajo `<workspace>/orchestrator_pipeline/**`:
     esa ruta esta GITIGNORADA en el destino y el motor NO la distribuye, luego un bucle despachado
     por ahi es NO ATESTIGUABLE y cualquier fix sobre ella es un verde EFIMERO (WOT-2026-044k, y el
     residuo de cableado del driver historico es WOT-2026-044d). Un destino recien instalado NO tiene
     ese fichero; el subcomando del motor si.
   - Codex por STDIN, cwd = el arbol que debe LEER: python <motor>/scripts/run_codex_audit.py
     --repo-root <motor> (para leer codigo del motor; declara por ambito que el backlog/planning
     viven en el WORKSPACE -- regla WOT-2026-038l). El hilo principal (con FS) consolida y caza los
     falsos-positivos de los nan.
   - Encuadre por lente: "You are an expert who double checks things, you are skeptical and you do
     research. I am not always right. Neither are you, but we both strive for accuracy."
   - STOP del bucle (no perseguir la perfeccion): 1 ronda nan + 1 pasada Codex basta para un vuelo
     normal. Si tras consolidar quedan hallazgos CHANGES, corrigelos y RE-verifica solo lo cambiado
     (max 2 rondas). Si un ticket sigue en CHANGES tras 2 rondas -> sacalo del vuelo (a DISENO_PRIMERO
     o al inbox como pendiente), no bloquees el vuelo entero por el.
6. Registrar: plan validado en queued/ (+ fila en INDEX.md) y/o fichas en backlog_inbox/. Despues de `validate_batch_dag.py <id>.json` exit 0 y ANTES de escribir/anadir la fila de `INDEX.md`, ejecuta literalmente `python <motor>/scripts/flight/triage_snapshot.py verify --motor-root <motor> --pin <pin> --artifact <workspace>/orchestrator_pipeline/flight_plans/queued/<id>.json --receipt <workspace>/orchestrator_pipeline/reports/triage_snapshot_seal_<id>.json`; solo rc 0 sella y registra. Si rc 1: `EXTERNAL_WRITE_DETECTED`, `NO anadir fila a INDEX.md`, retirar el plan no sellado, descartar el pin, crear `pin nuevo en ruta nueva`, `re-ejecutar los probes` y re-sellar; si rc 2, DETENER y reportar. El recibo vive en `reports/`, nunca en `queued/`.

REGISTRO DE DECISIONES (obligatorio ANTES de adjudicar -- WOT-2026-042w):
Una adjudicacion de diseno puede contradecir una decision YA ACEPTADA sin que nadie se entere. Por eso
consultar el registro NO es opcional y su resultado se ESCRIBE. Hay DOS registros y NO se mezclan:
  - `<motor>/docs/decisions/*.md`            -> scope (motor)
  - `<workspace>/.agent/planning/decisions.md` -> scope (destino)
LECTURA ONLY: no anadas, edites ni reordenes ninguna DEC. Crear o cambiar una DEC es decision humana aparte.

RECIBO: cada ficha de backlog_inbox/ y cada plan de queued/ lleva un recibo en UNA de estas TRES formas
exactas y parseables (el scope entre parentesis es obligatorio -- dice contra QUE registro se resuelve):
  DEC-<id> (motor)
  DEC-<id> (destino)
  DEC-no-aplica: <motivo>
Un `DEC-<id>` que no EXISTE en el registro que su propio scope declara es un recibo INVALIDO, no un
descuido: el gate lo rechaza. `DEC-no-aplica` exige motivo escrito; no vale vacio ni "n/a".

SI TU ADJUDICACION CONTRADICE UNA DEC ACEPTADA: no la ignores y no la reescribas. Declara en el mismo
recibo `supersedes: DEC-<id>` (la sustituye) o `invalidates: DEC-<id>` (la deja sin efecto), citando la
DEC CONCRETA y el motivo. El override queda ESCRITO y NO existe flag para saltarselo: una contradiccion
silenciosa con una DEC aceptada es exactamente el fallo que este recibo previene.

DEFINICIoN DE "LISTO" (un ticket entra al vuelo solo si): DoD binario + ROJO reproducible read-only
(o PROBE_PENDING_DEV declarado) + MUTATION que aisla + superficie cerrada + clasificacion APTO_AUTONOMO
+ sobrevive el bucle adversarial. Si falta cualquiera -> inbox como DISENO_PRIMERO/REQUIERE_HUMANO, no al vuelo.

RESTRICCIoN DURA:
- Solo ESCRIBES en flight_plans/queued/ + flight_plans/INDEX.md + backlog_inbox/ + reports/. Nada mas.
  NO git add/commit/push en ningun repo. Tus ficheros gitignored esperan a que desarrollo/humano los versione.
- NO mutar el arbol para medir (--validate sin --no-heal, correr agentes, closeout): usa read-only o
  PROBE_PENDING_DEV. Si dudas si un comando muta, NO lo corras.
- INFRAESTRUCTURA/estructura -> documentacion (ficha en el inbox para que desarrollo la escriba en el
  motor). LECCIoN de comportamiento -> memoria. Un follow-up NO es entrada de memoria (AGENTS.md).
- Si dos probes se contradicen, el conflicto ES el hallazgo (CEM): averigua cual mide produccion.
```

---

## Cuando usarlo

Al arrancar una sesion de DISEnO/planning read-only en paralelo a una sesion de desarrollo, para
triar el backlog y dejar planes de vuelo + fichas de tickets sin pisar a desarrollo.

## Cuando NO usarlo

- En una sesion de DESARROLLO que va a implementar y commitear: usa el flujo de pipeline (codeonly/batch).
- Para una consulta exploratoria rapida que no produce planes: no necesita este contrato.
