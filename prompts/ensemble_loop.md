---
role: orchestrator
route_kind: modulo
---
# Contrato: como lanzar un bucle de ensemble
<!-- PROMPT-SUMMARY
what: Procedimiento operativo para lanzar las lentes de un bucle de ensemble contra proveedores reales con ensemble_dispatch.py loop-round y verificar que la ronda cuenta.
when: Cada vez que una fase pide una revision adversarial (CONTRACT_AUDIT, MANAGER_REVIEW, CLOSE o DESIGN_REVIEW de una propuesta).
not: NO sirve para encargar una tarea a un backend (eso es un Builder real: builder_invocation_contract.md) ni define la forma 1->9->2 del bucle de gobierno (orchestrator_autonomous_ticket_batch.md).
-->

contract_id: cid-ensemble-loop-v1
source_of_truth: este prompt. Los prompts de gobierno (`orchestrator_autonomous_ticket_batch.md`,
`orchestrator_pipeline.md`, `orchestrator_launch_builder.md`, `orchestrator_session_close_full_audit.md`)
APUNTAN aqui para el procedimiento de despacho; si divergen, prevalece este prompt.

Alcance: el procedimiento OPERATIVO para lanzar lentes contra proveedores reales
(`scripts/ensemble_dispatch.py`) y verificar que el bucle cuenta. La FORMA del bucle de gobierno
(1->9->2, fases CONTRACT_AUDIT / MANAGER_REVIEW / CLOSE) sigue definida en
`orchestrator_autonomous_ticket_batch.md`; este contrato no la redefine. Origen: WOT-2026-086a.

Todas las rutas relativas de este documento son del MOTOR (`<motor>/scripts/...`) salvo las que llevan
`<destino>/`. Los artefactos de runtime del ensemble (`scorecard.jsonl`, `emitted_nonces.jsonl`,
`backend_leaders.json`, `backend_quarantine.json`) viven en `<destino>/.agent/runtime/ensemble/`: pasa
siempre `--project-root <destino>`.

## 1. Vocabulario (obligatorio en informes y prompts)

| Termino | Que es | Ejemplo |
|---|---|---|
| proveedor | la API o CLI que sirve modelos. En el codigo se llama `backend` | `nan_api`, `groq_api`, `codex` |
| modelo / lente | un perfil de `ensemble_profiles`, identificado por su `backend_key` | `BA11` = nan qwen3.6 |
| canal | `api` (sin acceso a ficheros) o `agent` (CLI con acceso a ficheros) | api: nan, groq, openrouter, nvidia, tokenharbor; agent: codex, opencode |
| refuter | la lente final con acceso a ficheros | codex (`BA05`) |
| emisor | quien emite el `challenge_nonce`; siempre el chat coordinador | `BA01` |

"backend IA" en `AGENTS.md` significa otra cosa (el producto que ejecuta un rol: Claude Code, Codex).
En este contrato no se usa "backend" suelto: se dice proveedor, modelo/lente o canal.

## 2. Una sola puerta: `loop-round`

El envoltorio fino `scripts/flight/round_command.py` prepara el bundle de una
ronda, emite el nonce y coordina dos invocaciones de `loop-round`. No sustituye
ni duplica la puerta: `loop-round` sigue siendo la unica via canonica para
ejecutar una lente y registrar su resultado.

Toda ronda de gobierno o de revision se lanza con `ensemble_dispatch.py loop-round`. Es la unica via que
registra la fila en `scorecard.jsonl`, avisa si el bundle no cumple el protocolo y sustituye la lente si
falla (familia -> rendimiento -> ultimo recurso).

PROHIBIDO usar `send_to_profile` (import directo) para gobierno o revision: no registra, no sustituye y la
ronda queda invisible para `leaders`, `status`, `check_loop_execution` y el dashboard. Es una primitiva
interna.

La cuarentena NO impide pedir un perfil concreto: `loop-round` lo llama aunque este en cuarentena. La
cuarentena solo filtra a los SUSTITUTOS (`resolve_fallback_backend`, `resolve_similar_fallback`) y a
`smoke`/`preflight`, que la saltan con `--ignore-quarantine`.

## 3. Procedimiento

### Fuente única de niveles y techos de uso (WOT-2026-221b)

La clasificación v2 y la tabla plana de techos viven en
`.agent/config/agents.json`, bajo `ensemble_registry`: `nivel`, `esfuerzo`,
`acceso`, `presupuesto`, `limite`, `uso_maximo` y `nivel_decidido_por` se leen
desde ese registro. La única tabla de techos es
`ensemble_registry.uso_maximo_por_tipo`, indexada por `base`, `medio`, `alto` y
`premium`; este prompt remite a la fuente y no re-declara sus valores.

Ejemplos de referencia (la verdad es `agents.json`; el test de coherencia
`tests/test_loop_registry_coherence.py` compara cada celda contra el registro y
la pone en rojo si divergen):

| Referencia | Nivel declarado |
|---|---|
| `nan/glm5.3` (BA255/BA268) | `premium` |
| `nan/mimo-v2.6-flash` (BA257): `role_models.REVISOR` heredado; el revisor de cada IM y TR lo fija `asignaciones` | `medio` |
| `gpt-5.6-luna` (BA05, `niveles` `[medio, alto]`) | `alto` |

### 3.1 Estado de los proveedores (antes de elegir lentes)

    python scripts/ensemble_dispatch.py quarantine --sync --project-root <destino>
    python scripts/ensemble_dispatch.py leaders --project-root <destino>
    python scripts/ensemble_dispatch.py status --project-root <destino>

`leaders` y `status` no se refrescan solos: regeneralos o declara su antiguedad (`generated_at`).
`status` es la ultima exploracion por lente, no el estado de ahora: un `alive:false` sin `failure_mode`
suele ser un timeout puntual, no una lente caida.

Disponibilidad: para las lentes `api`, `smoke --profile <p>` o `preflight` antes de gastar el bundle.
NO hagas ping a las lentes `agent` en cada arranque: un "PONG" a codex costo 11.278 tokens (medido
2026-09-29) porque el CLI carga el contexto del repo. Su estado sale de su ultima ronda.

### 3.2 Elegir lentes

Invoca `scripts/flight/review_level.py` y remite su criterio y parada a `.agent/rules/common/revision_proporcional.md`.

- Una lente por proveedor distinto, salvo que el usuario pida otra cosa.
- Criterio de entrada al pool por defecto: al menos 80% de rondas utiles con 5 o mas rondas medidas.
  Preferir modelos SIN limite de cuota: el ensemble comparte cupo con los agentes de implantacion.
- `codex` es el refuter: cuenta como lente independiente si su ronda es sustantiva y supera los filtros
  del checker (no es el emisor del nonce ni una sustitucion por `BA01`; ver seccion 4).
- El mismo `backend_key` repetido NO son dos lentes.
- La composicion de un bucle exige al menos una lente con `lens_class=verificadora` de familia distinta del autor; una lente `texto` nunca puede ser la unica. La familia la comprueba sola la orden, al despachar en `loop-round` y al integrar; que haya una lente `verificadora` no lo mira ninguna de las dos: compruebalo a mano con `check_loop_lenses` en `scripts/ensemble_dispatch.py` antes de gastar la ronda.

### 3.3 Preparar el bundle

1. Tres marcadores obligatorios (los comprueba `scripts/check_loop_bundle_protocol.py`; `loop-round` avisa
   si faltan): `INVENTARIO DE EVIDENCIA`; un presupuesto de exploracion (`PRESUPUESTO`, "no mas de ...");
   y la instruccion de responder `NO VERIFICABLE` (literal, con espacio) en vez de afirmar lo que no puede
   comprobar.
1-ter. Todo bundle dirigido a una lente con `lens_class=texto` declara `CLASE DE LENTE: texto` y lleva la evidencia embebida. `check_loop_bundle_protocol.py --requires-lens-class texto` lo exige; `loop-round` avisa si falta.
1-bis. (WOT-2026-059n) Si el bundle declara `CANAL: agent` (o declara reenvio de su salida a un proceso
   ejecutor), anade tambien `ROL DE LA LENTE: REVISOR/AUDITOR` (o `EJECUTOR`, si es un encargo real de
   implementacion). `check_loop_bundle_protocol.py` BLOQUEA si el canal declarado tiene capacidad ejecutora
   y falta esta seccion; sin `CANAL:` declarado en absoluto, solo avisa (deuda de adopcion, no se bloquea
   retroactivamente). Origen: un bundle `agent` sin framing dejo a una lente con filesystem real confundir
   una propuesta de diseno con un encargo de implementacion.
2. Lentes `api` (sin ficheros): pega la evidencia (fragmentos y mediciones con su comando). Nunca les pidas
    "comprueba si existe X". El bundle dirigido a una lente sin ficheros NO debe pedirle que rellene una
    seccion de "Evidencia propia del Manager" (esa seccion es exclusiva de quien ejecuta comandos reales).
3. Lentes `agent` con `repo_scope: destino` (codex): su directorio de trabajo es el DESTINO y leen el motor
   por ruta absoluta (desde WOT-2026-042v; `resolve_lens_repo_root` en `ensemble_dispatch.py`). Dales rutas
   absolutas.
   Si el destino no se resuelve, la fila lo declara en `lens_scope` (`motor:destino-no-resoluble`): en ese
   caso la lente NO vio el destino y su "no existe" sobre un artefacto del destino no vale.
   Cuando `repo_scope: destino`, anade ademas un bloque `INVENTARIO GIT-IGNORED` con la salida de
   `git status --ignored` del destino, para que la lente sepa que rutas existen pero no se incluyen
   en el bundle por estar ignoradas por Git.
3-bis. Verificacion de alcance fisico: SI la lente tiene `CANAL: agent` (o `repo_scope: destino`),
   NO basta con afirmar "no existe X" en prosa. Pide a la lente que verifique con `Test-Path` (Windows)
   o `ls`/`file` (Unix) antes de emitir un "no existe"; si una ruta se referencia como "no existe" en
   el bundle o en el informe, la lente debe incluir el comando que usó para verificarlo (y su salida).
4. Envia a cada lente solo lo que tiene que revisar. Un bundle de mas de 15 KB a un modelo razonador suele
   acabar en `empty_content_despite_sentinel`: pasa antes
   `preflight --content-sample-file <bundle> --backend-keys <lista>`. Limite medido: el preflight valida el
   comienzo del bundle, no el bundle entero.
5. Si generas el bundle con un heredoc de Bash, pon el delimitador entre comillas simples. Sin comillas,
   Bash ejecuta las comillas invertidas del texto y borra palabras del bundle. Si el texto lleva apostrofos,
   escribelo con una herramienta de ficheros en vez de con un heredoc.
6. **Canal `agent` via Kilo (WOT-2026-108b): el bundle no autocarga `AGENTS.md`.** Igual que para un
   Builder real (`prompts/builder_invocation_contract.md` Seccion 1.6), una lente con `CANAL: agent`
   despachada con `-f <bundle>.md` NO ve `AGENTS.md` ni ningun puntero de capa 2 salvo que el bundle lo
   pida EXPRESAMENTE. Si la revision depende de alguna convencion del repo (nomenclatura, gates,
   arquitectura de seguridad), el bundle debe instruir leer `AGENTS.md` -- y sus punteros de capa 2 si la
   revision toca memoria -- antes de verificar `scripts/check_builder_dispatch_prompt.py <bundle>`. No
   aplica a lentes `api` (sin filesystem: no pueden leer nada por su cuenta, y el bundle les pega la
   evidencia directamente, ver punto 2 de esta seccion).
7. **El contrato citado va EN el bundle, no por ruta (WOT-2026-042y).** Si el artefacto que la lente va a
   auditar CITA un contrato (una ruta bajo `prompts/` o `.agent/rules/`), un bucle que solo audite
   coherencia interna del artefacto NO PUEDE ver lo que el artefacto OMITE de ese contrato -- es la clase de
   falso verde medida 2026-07-29 (un prompt de arranque paso un bucle de 4 lentes sin que ninguna detectara
   que faltaban tres secciones enteras del contrato del ejecutor, porque a las lentes se les paso el prompt
   y sus contratos por REFERENCIA, no por CONTENIDO). Por tanto: incluye en el bundle el CONTENIDO del
   contrato citado, no solo su ruta. Si el contrato no cabe completo en el presupuesto del punto 4, incluye
   solo sus secciones normativas (tablas de fases, campos marcados obligatorios, identificadores en
   mayusculas con guion o guion bajo como `MANAGER_REVIEW` o `GROUP_STOP_REPORT`, lineas `**OBLIGATORIO**` /
   `**NUNCA**` / `**SIEMPRE**` / `**PROHIBIDO**` / `**BLOQUEANTE**` / `**NON-NEGOTIABLE**`) y DECLARA
   explicitamente en el propio bundle que secciones se omitieron y por que -- omitir contenido sin
   declararlo deja el bundle en el mismo punto ciego que la ruta sola. Antes de enviar el bundle, verifica
   la cobertura de clausulas con `python scripts/check_contract_clause_coverage.py --artifact <bundle o
   artefacto auditado> --project-root <root>`: enumera, por cada contrato citado, los identificadores
   normativos ausentes del bundle. Un artefacto que legitimamente ENRUTA a un contrato sin re-declararlo
   (regla del repo "skill apunta, prompt gobierna") no falla por no copiar el texto completo -- basta con
   que NOMBRE el identificador y su fuente en el bundle.

8. **Declaracion de alcance: las lentes de este bucle auditan CONFORMIDAD, no EFECTOS (WOT-2026-043n).**
   Cada lente del repertorio (punto 7 incluido) mira hacia DENTRO del artefacto -- si es coherente con su
   propio contrato -- nunca hacia FUERA -- que efectos crea en el mundo que ningun contrato cubre. Un
   artefacto que ORDENA dispatch externo, push, borrado irreversible o un gasto desproporcionado de
   contexto/tokens puede ser PERFECTAMENTE COHERENTE con su contrato (el contrato lo ordena), y por eso
   ninguna auditoria de conformidad lo detecta -- es la clase de falso verde medida 2026-07-29 (el ejecutor,
   no el bucle de 4 lentes, caso que el prompt de arranque de WOT-2026-042q ordenaba fan-out a 5 backends
   externos sin declarar quien autorizaba la publicacion, y una lectura de 1.070 lineas de contratos antes de
   una re-medicion que podia dejar el vuelo MOOT). Antes de enviar un bundle cuyo artefacto ORDENA acciones,
   ejecuta `python scripts/check_high_impact_action_consent.py --artifact <bundle o artefacto auditado>`:
   bloquea nombrando la categoria (`dispatch_externo`, `push`, `borrado_irreversible`,
   `gasto_desproporcionado`) si el artefacto la ordena sin declarar quien autoriza (campo `Autorizacion:` o
   `autorizado por <quien>` en el propio artefacto). Un artefacto que solo ordena acciones locales y
   read-only pasa sin exigir nada.

### 3.4 Rondas de gobierno: nonce antes de la ronda

Las fases de gobierno (`CONTRACT_AUDIT`, `MANAGER_REVIEW`, `CLOSE`) exigen nonce (WOT-2026-040i). Sin el,
`loop-round` bloquea sin gastar la llamada.

`challenge_nonce es la identidad de ejecucion`: unico por emision, sin duplicados (953 nonces,
953 distintos, medido 2026-09-30). `loop_id` designa la FORMA del bucle (`UNI-N`, `DBL-N`, `ROL-N`,
`CHA-N`); el campo `challenge_nonce` es la identidad de la EJECUCION concreta. WOT-2026-086f: se rechazo
anadir un campo nuevo `shape_id`/`run_id`; el nonce ya cumple ese rol.

     python scripts/ensemble_dispatch.py emit-nonce --commit-sha <sha> --loop-id <forma registrada> \
         --issuer-backend-key BA01 --project-root <destino>
     python scripts/ensemble_dispatch.py loop-round --profile <perfil> --backend-key <BAxx> --rol challenger \
         --content-file <bundle> --ticket <ID> --task-type <task_type> --phase <FASE> --loop-id <forma> \
         --commit-sha <sha> --challenge-nonce <nonce> --data-sensitivity public --project-root <destino>

`--loop-id` debe ser una forma registrada en `ensemble_registry.loop_shapes` de `agents.json` (p.ej.
`UNI-4`, `DBL-4`, `CHA-1`) o un alias legacy (`L700`, `L720`...) que resuelve a una forma. Si no,
`emit-nonce` emite un WARN; si la forma resuelta esta `deprecated`, tambien avisa. `validate_loop_id` en
`scripts/ensemble_dispatch.py` realiza la resolucion de alias y la validacion.

Revision de una propuesta sin commit: fase `DESIGN_REVIEW`, sin nonce, `loop_id` `EXPLORATORY-<tema>`.

`--task-type` debe estar en `TASK_TYPES`. Si no, `loop-round` rechaza, registra el intento con
`failure_mode: usage-error` y sale con codigo distinto de 0.

Valores por fase del ciclo (literal de `PHASE_LOOP_PARAMS` en `scripts/discover_skills.py`, validado por
tests contra `ensemble_dispatch`):

| Fase del ciclo | --phase | --task-type | Nota |
|---|---|---|---|
| F1-backlog | TRIAGE_AUDIT | triage | - |
| F3-auditoria-contrato | CONTRACT_AUDIT | contract-audit | - |
| F6-revision | MANAGER_REVIEW | code-review | `prose` si el entregable es documentation/research/analysis (decision provisional) |
| F7-cierre-sesion | CLOSE | contract-audit | - |

### 3.5 Lanzar

- Lentes de proveedores distintos, en paralelo. Varias del mismo proveedor: como maximo 4 a la vez (nan
  devolvio 429 con 8 concurrentes, medido 2026-09-29) o en secuencia con pausa.
- No declares muda una lente hasta que su proceso haya terminado.

### 3.6 Verificar cada ronda (un exit 0 no basta)

1. Codigos de salida de `loop-round`: 0 la ronda aporto; 1 `[BLOCKED]` (rechazada antes de llamar);
   2 `[ERROR]`; 3 `[NO-APORTA]` (la ronda corrio y se registro, pero el transporte fallo o la respuesta vino
   vacia). Aun con 0, mira la fila del scorecard (`outcome`, `failure_mode`, `output_chars`): una
   sustitucion automatica puede haber respondido en lugar de la lente pedida.
   Si la lente pedida es el mismo modelo (P33, identificado por `MODEL_FAMILY_MAP` y la linea canonica) que el autor_modelo o el revisor_modelo declarados en FICHA_<ticket>.md -- o con los overrides --author-model backend|model y --reviewer-model backend|model, que mandan sobre la ficha -- loop-round la rechaza con [BLOCKED] ANTES de llamar y sin fila; tambien bloquea si es de su familia y no se puede identificar. Declara autor_modelo y revisor_modelo en la ficha ANTES de lanzar lentes (regla de proceso, WOT-2026-200a). Lo no verificable (ficha ausente, declaracion en PENDIENTE o familia sin resolver) solo avisa `familia no verificable` por stderr y la ronda sigue; ese aviso no bloquea por si solo.
2. Si falla el CLI de un agente, la fila lleva `failure_mode: transport_failed: rc=N; <clase>` (misma
   taxonomia que el canal `api`: `quota_exhausted`, `model_unavailable`, `network_timeout`, `unknown`) y
   la `evidencia` incluye la cola de su stderr tras `[stderr]`. Un fallo de cuota/red del canal `agent`
   tambien deja evento de fallback y entra en cuarentena (ver 3.7).
3. Si la sustitucion automatica cayo en `proposer_claude` (`BA01`) -- stderr muestra
   `[fallback] ... sustituido por 'proposer_claude'` --, esa respuesta NO es una lente independiente.
4. Gobierno: `python scripts/check_loop_execution.py --commit-sha <sha> --project-root <destino>`.
5. Comprobaciones mecanicas sin modelos (WOT-2026-088n), antes de contar la ronda como cerrada:
   `python scripts/check_ghost_ticket_ids.py --project-root <destino>` (fantasmas de ids citados
   en los commits del ticket), `python scripts/check_process_decision_search.py <artefacto>`
   (si el artefacto se autodeclara `DECISION DE PROCESO:`) y
   `python scripts/filter_lens_output.py --lens-output <salida de la lente> --root <root>`
   (ruido y citas), solo sobre las salidas de `loop-round`. `record` y `loop-round` miden la cita,
   la apuntan en `cita`, avisan por stderr con `AVISO CITA: <estado>` y el acumulado `CITAS ...`,
   y no descartan ni cambian el rc. En `loop-round` el formato lo anade la orden en las rondas con
   commit y nonce, salvo `exploracion`; en el resto, lo aporta el apartado "Formato de respuesta lens-answer/v1" de
   `prompts/_shared/encargo_corto_template.md`. La seccion 4.1 de
   `docs/protocol/sistema_agnostico_celdas_y_lentes.md` rige el registro de las lentes ejecutadas
   por una sesion T3. Quien adjudica comprueba que la cita prueba lo que dice.
   La restriccion de rol de qwen3.6/gemma4 en el panel P34/P35 vive en
   `docs/protocol/sistema_agnostico_celdas_y_lentes.md`, seccion 8.1 (X-09).
   **Declarado: estas tres comprobaciones NO detectan el caso de anclaje** -- una
   lente que cita `fichero:linea` REAL y aun asi afirma una premisa FALSA sobre esa cita -- porque
   el puntero es real y ningun filtro de "exige fichero:linea" lo atrapa (NON-GOAL declarado en el
   docstring del filtro de salida de lentes citado arriba). Ese caso sigue exigiendo lectura humana/Manager de la
   cita contra el arbol real. Usa la plantilla `prompts/_shared/encargo_corto_template.md` para encargos cortos a lentes/V1. La disponibilidad previa de cada lente (ver 3.1) no la repite este punto.

### 3.7 Cuarentena por cuota/red/`unknown` del canal `agent` (WOT-2026-086k, ampliado por WOT-2026-086u)

Un fallo del canal `agent` (codex/opencode) llega como TEXTO, no como excepcion, asi que no pasa por la
sustitucion automatica. Desde WOT-2026-086k `loop-round` SI escribe el evento de fallback cuando ese texto
trae el prefijo `[transport-failed]` y la clase derivada es `quota_exhausted` o `network_timeout`; desde
WOT-2026-086u la clase `unknown` TAMBIEN lo hace (p.ej. el `UnknownError` de opencode-go): el evento va a
`fallback_events.jsonl` y de ahi `quarantine --sync` lo proyecta en `backend_quarantine.json`. La condicion
exige ademas `channel == "agent"`: un backend `api` cuyo texto empezara por el prefijo no escribe evento.
No hay sustitucion automatica del canal `agent`: `fallback_profile`/`fallback_backend`/`fallback_backend_key` = `null`.

El parser reconoce las TRES variantes con que codex da la hora de reset (en hora LOCAL), sin distinguir
mayusculas: solo-hora ("try again at 3:05 PM"), con fecha explicita ("or try again at Jul 28th, 2026 7:56
PM") y sin hora ("or try again later.", que cae al TTL por defecto). El ancla temporal es el `ts` del
EVENTO de fallo, no el momento del `sync`: una hora solo-hora ya pasada respecto al evento cae al TTL,
nunca se asume el dia siguiente. Si hay varias menciones de `try again` (codex hace eco del prompt), manda
la ULTIMA. `failure_detail` guarda esa ultima linea recortada a 300 caracteres; si no hay ninguna, los
ultimos 300 caracteres de la cola de stderr. La clase `unknown` JAMAS deriva `reset_at`: usa el TTL por defecto.

Efecto: VISIBILIDAD, no bloqueo. La lente aparece en `quarantine --sync` y queda excluida como sustituto y
de `smoke`/`preflight`; NO bloquea `loop-round`, que sigue llamando al perfil pedido aunque este en
cuarentena (seccion 2).

### 3.8 Compatibilidad de `loop_id` por lector

| Lector | Antes (L###) | Despues (UNI/DBL/ROL/CHA-N + alias) |
|---|---|---|
| `scorecard.jsonl` | `loop_id` = `L700`/`L710`/`L720`/`L800` | Filas historicas intactas; las nuevas usan la forma directa |
| `emitted_nonces.jsonl` | `loop_id` = `L###` | Igual: el ledger registra lo que se emite |
| `check_loop_execution` | Agrupa por `loop_id` `L###` | Resuelve alias via `loop_shapes[loop_id].alias_of` |
| `phase_value_report` (dashboard) | Filtra por `L###` | Acepta alias legacy y formas directas |
| `leaders` | Backend leaders por `L###` | Mismo: los leaders se calculan por backend_key, no por forma |
| `prepush_check` (token `loop=<id>`) | Token `loop=L700` | Acepta alias legacy y formas directas; `validate_loop_id` advierte si deprecated |
| `fallback_events.jsonl` | Fallback por `L###` | Igual: los fallbacks son por backend_key/perfil |
| `adjudicate` | Adjudica por `loop_id` `L###` | Resuelve alias antes de adjudicar |

### 3.9 Mudez por modelo, lector efectivo y bundle por canal

Tres hechos medidos en la propuesta v3 del proceso portable (secciones 4.4 y 4.6), que este procedimiento
hereda:

- La mudez depende del MODELO, no de un tamano global: un bundle que un modelo responde puede dejar mudo a
  otro. El umbral de 3.3 es una senal, no una regla universal.
- Una lente con ficheros cuenta como LECTORA solo si hay recibo de lectura (llamadas a herramientas de
  lectura en el log del CLI) y su salida cita `ruta:linea` comprobable; si responde sin leer, cuenta como
  lente sin ficheros y se declara.
- El bundle va POR CANAL: el de FICHEROS lleva rutas absolutas y la lista "verifica X en <ruta>", sin
    framing de lente sin ficheros; el de TEXTO lleva el contenido (contrato por contenido) y su framing.
- Una lente SIN ficheros (ver la definicion de "lente sin ficheros" en este mismo punto: "si responde sin
    leer, cuenta como lente sin ficheros") SOLO puede responder `NO VERIFICABLE` ante un hallazgo que
    requeriria leer el repo; su marca `CONFIRMADA` sobre ese hallazgo se DESCARTA (no cuenta como
    confirmacion independiente); un hallazgo de severidad "alta" emitido por una lente sin ficheros NO
    decide por si solo -- lo adjudica el Manager, y la adjudicacion del Manager debe citar un comando
    real que lo verifique.

### 3.10 Verificar `timeout_s` del backend antes de lanzar (WOT-2026-timeout-kilo, 2026-10-15)

**Antes de lanzar, verifica `backends.<backend>.timeout_s` en `agents.json` DEL MOTOR** (no del
destino: editarlo ahi es un no-op, el dispatcher lee `backends.<backend>` del `agents.json` que
`ensemble_dispatch.py` carga en su propio repo). Si no esta declarado, cae al default de 300s
de `ensemble_dispatch.py:1944` -- insuficiente para cualquier encargo que no sea una ronda breve
de revision.

El timeout se configura por **`backend`** (`kilo`, `opencode`...), NUNCA por `backend_key`
(`BA02`/`BA03`/`BA07`/`BA08` son todos `backend: kilo` y comparten el MISMO `timeout_s`): no
edites el perfil, edita `backends.<backend>.timeout_s`.

Caso real medido (2026-10-15): `backends.kilo` no declaraba `timeout_s` mientras todos los
backends `api` si lo hacian (900s). Un Builder real lanzado sobre `challenger_kilo_qwen`
(canal `agent`, `write: true`) murio a los 300s **habiendo ya escrito en disco de verdad**
(movio una carpeta, edito un test) -- el timeout corto el proceso a mitad de trabajo real, no
detecto un backend caido. El scorecard de la sesion ya tenia el patron ANTES de ese incidente:
varias rondas `kilo` topando exactamente en 300-301k ms junto a rondas que completaban con
exito hasta 259k ms (distribucion bimodal con cola larga, el MISMO patron que motivo subir
`opencode` a 900s en `ensemble_dispatch.py:1994-2014` -- ajuste que nunca se replico para
`kilo`). Correccion de cifra (bucle adversarial, lente con lectura directa del scorecard,
2026-10-15): un recuento informal de "2 fallos previos en la sesion" resulto impreciso -- el
recuento real depende de como se defina "sesion" (1 fallo el mismo dia calendario antes del
incidente motivador, o 5 si se agrupa por `loop_id`), nunca exactamente 2. Mide con `grep` del
patron literal `RuntimeError: backend CLI sin respuesta tras` sobre el scorecard completo antes
de citar una cifra.

Si el `backend_key` que vas a usar ya tiene fallos `RuntimeError: backend CLI sin respuesta
tras <N>s` en rondas anteriores del MISMO scorecard, esa es la señal de subir `timeout_s` de
ESE BACKEND antes de relanzar -- no reintentar con el mismo valor esperando suerte.

**Riesgo a sopesar, no solo beneficio:** subir el timeout de un canal `agent` con `write: true`
y sin sandbox verificable (ver la `write_enforcement_note` de `kilo` en `agents.json`) amplia la
ventana durante la cual un agente descarriado puede escribir en disco sin que nada lo corte.
No es gratis dar mas tiempo; es aceptar mas ventana de ejecucion desatendida. Ademas, un timeout
mas largo puede ENMASCARAR un cuelgue real si la expectativa de diseno de ese backend era ser
rapido: antes de subir el techo, confirma que la cola larga es TRABAJO legitimo (compara con
rondas lentas que si completaron, no solo con las que murieron en el limite) y no un sintoma de
otra causa.

**`loop-round` no distingue "ronda de revision breve" de "encargo de implementacion completo"
(Builder real).** El presupuesto de tiempo lo decide quien lanza, dimensionado a la carga real:
una revision de bundle y un Builder moviendo ficheros no tienen el mismo perfil de duracion, y
el mecanismo (`loop-round`) es el mismo para ambos casos -- la responsabilidad de no reusar un
timeout pensado para revision en un encargo de implementacion es de quien lo invoca.

Esta verificacion es NORMA documentada, no barrera mecanica: un check automatico (preflight que
lea `backend_key -> backend -> timeout_s` y avise/bloquee si falta en canal `agent`+`write:true`)
queda declarado como mejora pendiente, no implementado aqui.

### 3.11 Comprobacion antidistorsion (bundle de texto vs repo real)

ANTIDISTORSION: la lente verificadora (`lens_class=verificadora`) revisa que el bundle de la lente texto represente fielmente el repo mediante una instantanea `git archive` del HEAD en su cwd; si el bundle tergiversa u omite el codigo real, la verificadora lo refuta citando ruta:linea desde su instantanea; el lanzador NO puede curar la evidencia del bundle (una evidencia falsa no se repara reenviandola: la verificacion del repo real es la barrera).

## 4. Definicion unica de "lente independiente"

Cuenta como lente independiente una ronda que cumpla TODO:
- `event == "ronda"` con respuesta sustantiva segun `check_loop_execution.is_substantive` (no muda:
  `output_chars != 0`, `outcome != "no-aportacion"`, evidencia no vacia);
- `backend_key` distinto de las demas lentes contadas;
- no es el emisor del nonce;
- no es una sustitucion por `BA01`.

Las ramas (`comun`/`dif`) y los prompts distintos NO multiplican lentes: solo cuentan `backend_key` distintos.

**Ejecutar una ronda valida no es lo mismo que AUDITAR un commit (WOT-2026-044l, DoD f).** El join
commit+nonce+backend_key de arriba prueba que una lente RESPONDIO a un challenge de ese commit, pero no que el
bundle que recibio fuera el diff de ese commit: un `--commit-sha` pasado por inercia desde un bucle sobre OTRA
cosa pasa esa barrera igual (medido 2026-08-11: 17 citas del mismo commit entre tres bucles ajenos, 0
legitimas). Cuenta como ronda que AUDITA un commit la que cumple las TRES condiciones a la vez: `ticket ==
dueno del commit`; `phase` en `{CONTRACT_AUDIT, MANAGER_REVIEW}`; `output_chars > 0`. Es el criterio que el
propio auditado eligio al reconstruir la independencia a mano para ese incidente -- declararlo aqui evita que
cada orquestador tenga que acertarlo de nuevo. `check_loop_execution.auditing_rounds_for_commit` lo aplica;
`check_loop_execution.foreign_bundle_rounds` complementa comparando `bundle_sha256` (el hash del contenido
EXACTO que el despachador envio, scorecard WOT-2026-044l) entre las rondas de un mismo commit, para nombrar
las que auditaron un bundle distinto del mayoritario. Ambas son ADITIVAS (diagnostico): no cambian el veredicto
de `distinct_execution_backends` ni bloquean nada por si solas.

## 5. Minimos por tipo de entrega

Los fija `check_loop_execution.min_distinct_for(deliverable_type)`: `code`/`mixed` 4, `analysis` 3,
`research`/`documentation` 2. `EXPLORATORY` no tiene barrera. Si tras las sustituciones no se llega al
minimo: reintentar una vez con el siguiente candidato (nunca `BA01`); si sigue sin llegar, el informe declara
el bucle `INSUFICIENTE` y no vale como gobierno. Si `agents.json::ensemble_registry.eligible_coverage`
declara cobertura para esa fase y ese repositorio de entrega, manda su `min_distinct` y solo cuentan las
claves de su lista; hoy, `MANAGER_REVIEW` en `repo_motor` y en `repo_destino`, 2 en los dos.

## 6. Informe de cada bucle

Para cada lente pedida: `backend_key`, proveedor, resultado (`util`, `mudo`, `transport-failed`,
`sin-cuota`, `bloqueada-privacidad`, `sustituida-por-<bk>`, `sustituida-por-BA01`) y si cuenta como
independiente. Por cada nonce, declara `pedidas`, `vivas` y `perdidas`; no presentes la rama como
completa cuando `completa=false`. Al final: lentes independientes conseguidas frente al minimo exigido,
y el veredicto de cada una.

## 7. Uso minimo

Una cuenta por proveedor: nunca cuentas extra para esquivar limites. Sin agregadores de terceros entre el
motor y el proveedor. En cada bundle, solo lo necesario. Ping o preflight antes de mandar un bundle grande.
Los cupos se comparten con los agentes de implantacion: preferir modelos sin limite.

## 8. Bundles sobre fichas: umbral K-103

Esta seccion es el hogar unico del literal K-103 dentro de `prompts/`. Las plantillas
de bundles y los bundles de lentes futuros citan esta seccion por su fuente; no copian
el umbral ni re-declaran criterios de otros prompts.

Para cada hallazgo de una lente sobre una ficha se usa exactamente un nivel y la
etiqueta `FAMILIA:<regla generadora violada>`:

- `BLOQ`: implementar-imposible o contradice regla ratificada.
- `MAYOR`: solo si rompe una propiedad NOMBRADA del DoD.
- `MENOR`: el resto, incluido todo mutante fuera del DoD, que pasa a obligacion del IM.

Esta es una prohibicion de alcance: esta prohibido ordenar a una lente construir mutantes o buscar casos fuera de la regla generadora de la ficha. La lente comprueba la regla generadora y sus propiedades nombradas; no fabrica escenarios ajenos a ella.

P38 gobierna el tope de rondas con `CHANGES` por TICKET: es un contador durable del
ticket y exige causa raiz por clase en la tercera ronda, sin cuarta ronda automatica.
Es distinto del tope de pipeline `max_rounds=2` que aplica al bucle proposer/challenger
de `scripts/ensemble_dispatch.py`: el codigo lee ese valor del pipeline y limita sus
propias rondas. Por tanto, P38 manda al contar CHANGES del ticket y `max_rounds=2`
manda al despachar ese pipeline; son objetos distintos hasta que se demuestre lo
contrario y uno no sustituye al otro.

## 9. Pendiente (todavia no existe; no lo invoques)

- `gov_stage`/`step`: WOT-2026-086g.
- Comando `loop` con valores por defecto para chat: WOT-2026-086i.

## 10. Referencias: N1 y D1 de la propuesta v3 (ficha 093)

Trazabilidad a la propuesta v3 del proceso portable (revision C4). NO son criterio nuevo:
documentan por que este contrato dice lo que dice, y el criterio vive en las secciones de
arriba.

<!-- N1 (nota de diseno 1): corregir este contrato -- decidir si el refuter cuenta (cuenta
     si su ronda es sustantiva), listar --task-type por fase (tabla 3.4), fijar el umbral
     de mudez por MODELO y no un tamano global (3.9), y ordenar la numeracion 3.x.
     Aplicado arriba; lo vigila tests/unit/test_ensemble_loop_contract_sync.py. -->
<!-- D1 (detalle 1): el refuter (codex) cuenta como lente independiente si su ronda es
     sustantiva; el checker excluye al emisor del nonce, las rondas mudas y las
     sustituciones por BA01 (definicion unica, seccion 4 de este contrato). -->
