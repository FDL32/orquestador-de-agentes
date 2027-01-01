# Vocabulario canonico (WOT-2026-114c)

> Modulo movido desde `AGENTS.md` seccion "## Vocabulario canonico" (Fase 2 de la Palanca A,
> `docs/followups/palanca-a-raiz-agents-md-diseno.md`). Cuerpo verbatim, sin resumir (non-goal
> duro de `prompts/doc_optimization.md`). La cuspide en `AGENTS.md` conserva las frases
> normativas literales (prohibiciones duras / refutaciones) y un puntero aqui.

No usar "workspace" a secas: el termino es ambiguo porque describe tanto el repo destino como el entorno multi-root del IDE.

| Termino | Descripcion |
|---------|-------------|
| `repo_motor` | `orquestador_de_agentes/` -- motor portable, fuente canonica del sistema. Tiene su propio repo git. No contiene estado operativo de tickets. |
| `repo_destino` | El proyecto que usa el motor. Tiene su propio `.agent/` con estado operativo (tickets, memoria, config). Nunca comparte estado con otros destinos. |
| `workspace_activo` | Raiz operativa con `.agent/` desde la que corre el ticket actual. En la topologia actual coincide con `repo_destino`. Se configura via `AGENT_PROJECT_ROOT` o `motor_destination_link.json`. |
| `entorno_multi_root` | IDE abierto con `repo_motor` + `repo_destino` a la vez (VS Code multi-folder workspace). No es un concepto de codigo: solo describe el entorno de desarrollo. |

### Tipos de SESION: DISENO vs DESARROLLO (WOT-2026-039c)

Solo hay DOS tipos de sesion (DISENO y DESARROLLO), distintos de las clases CO, IM y TR de la seccion siguiente, y este es su vocabulario canonico. **No usar "research"** para
designarlas: lo que produce una sesion de planificacion es un DISENO (un artefacto: el flight plan,
la ficha, el DAG), no una investigacion.

| Termino | Que hace | Escribe en | Prompts (bootstrap / cierre) |
|---------|----------|------------|------------------------------|
| `sesion_diseno` | Tria el backlog, disena planes de vuelo (el flight plan, artefacto de diseno; no la capa vuelo de la seccion siguiente) y redacta fichas. READ-ONLY sobre el codigo: NO implementa, NO commitea codigo, NO escribe `backlog.md`. Enmienda P19: pueden modificar el backlog y los demas documentos de registro, activacion y cierres de tickets para mantener el estado actualizado. | `queued/`, `reports/`, `backlog_inbox/` | `orchestrator_session_bootstrap_design.md` / `orchestrator_session_close_full_audit_design.md` |
| `sesion_desarrollo` | Ejecuta los pipelines de un vuelo: implementa, commitea, mueve `queued/ -> in_flight/ -> done/` y escribe `backlog.md`. | codigo, `backlog.md`, `in_flight/`, `done/` | `orchestrator_session_bootstrap.md` / `orchestrator_session_close_full_audit.md` |

El contrato de no-colision entre ambas vive en `<destino>/orchestrator_pipeline/flight_plans/INDEX.md`.

### Vuelo, pipeline, ticket y sesion (WOT-2026-219c)

ESTADO: RATIFICADO POR EL USUARIO (mensaje 79a7252a-9bce-4f9c-a823-ae913b9373d9, web, 2026-11-23: "ratifico 219c"). D-V = A (7dba5ae6-a7c1-4153-bba2-4c8b5dca94e8) y las cinco recomendaciones (a42a125d-b6fb-4d3f-a1e0-2d16cb137169); el literal de esta seccion y las enmiendas de redaccion de la ronda de lentes quedan ratificados.

Definiciones canonicas, cada una con su principio y su fin:

| Termino | Definicion | Principio | Fin |
|---------|------------|-----------|-----|
| `vuelo` | Espacio de operacion autonoma CONTINUA sobre UN destino (`repo_destino` / `workspace_activo`), con id, rama, carpeta de estado, roster, registro de sesiones, cadena de relevo y conjunto de herramientas. | Se abre con una autorizacion tipo GO del usuario (regla de apertura abajo). | Lo cierra el usuario (regla de cierre abajo); NUNCA termina solo por un push. |
| `pipeline` | Conjunto de tickets de un vuelo que se ejecuta y se cierra JUNTO: pasa por admision, implantacion y revision. | La coordinadora congela su cola. | UNA suite canonica verde sobre el HEAD final Y cada repo con commits del pipeline con su push autorizado (una frase por repo), o el descarte declarado por el usuario (el pipeline queda DESCARTADO); con un solo repo publicado el pipeline sigue ABIERTO. |
| `ticket` | Ficha mas fila de backlog; se trabaja con cualquier combinacion de sesiones CO, IM y TR. | Alta con recibo. | Cierre con `commit:<sha>`. |
| `sesion` | Hilo de T3 de clase CO, IM o TR. `orquestadora` es el termino legacy de la coordinadora CO. RELACION CLASE-TIPO: la clase (CO, IM o TR) identifica el hilo y su funcion en el vuelo, el tipo (DISENO o DESARROLLO) dice que escribe y que puede tocar, y ninguno sustituye al otro. | Creacion del hilo, con su codigo de sesion. | Hilo cerrado o relevado. |

Un vuelo contiene pipelines sucesivos: el cierre de un pipeline (fila `pipeline`) no cierra el vuelo, que continua.

- **Regla de apertura:** un vuelo se abre cuando hay 2 o mas tickets a implantar en el destino, sin numero fijo en el canon; un ticket suelto sigue el pipeline normal. Lo abre la coordinadora del destino con autorizacion tipo GO del usuario. El contador de sesiones CO es GLOBAL y no reutiliza numeros. Esta regla no reinterpreta vuelos antiguos de un solo ticket.
- **Cierre de vuelo:** el usuario cierra un vuelo por EVENTO (p. ej. el destino ya no tiene trabajo o cambian las herramientas); vale para TODOS los vuelos.
- **Objetivo de la CO:** lo fija el PRIMER aviso de contexto que salte (rc 3 o rc 4).

`flight plan` (`PLAN_VUELO_*`) es el nombre del artefacto de diseno, no un concepto de esta capa; no cambia el contrato de `sesion_diseno`.

### Palabras del vuelo (WOT-2026-219g)

Qué quiere decir cada palabra que usan las sesiones entre ellas y con el usuario. Esta tabla define y remite: la norma vive en la fuente de la tercera columna, y si las dos difieren manda la fuente. `P<n>` es una fila de `vuelo_pilares.md`. En un destino con equipo manda antes su fichero de normas vigentes: allí un pilar puede estar cambiado o no aplicar (`vuelo_pilares_destinos.md`).

**Palabra nueva:** la añade aquí la misma entrega que empieza a usarla en una norma, una plantilla o un aviso. Una palabra que solo se usa en un destino, o que allí quiere decir otra cosa, va en `.agent/glossary.md` de ese destino.

| Palabra | Qué es | Dónde se regula |
|---------|--------|-----------------|
| CO, coordinadora | Clase de sesión que lleva un vuelo: lanza las IM y los TR, integra, da de alta y habla con el usuario. La «activa» es la que figura como `orquestador` en el roster; puede haber otras ya relevadas y sin asentar. | P3, P10, `.agent/rules/common/arranque_coordinadora_agnostica.md` |
| supervisora | Puesto que vigila a la coordinadora y gestiona su relevo; lo ocupa la coordinadora anterior. En el roster del motor se llama `supervisor`. No es el `Supervisor` del bus, que es un programa. Un destino con equipo tiene la suya; a la del motor le consulta las dudas de cómo coordinar. | P21, P25, `docs/protocol/flight_supervision.md`, `.agent/rules/common/vuelo_pilares_destinos.md` |
| IM, implantadora | Clase de sesión que implanta UN ticket y lo entrega para integrar. | P1, P2, P30 |
| TR, triaje | Clase de sesión que estudia un trabajo pendiente, comprueba que se puede encargar y escribe su ficha; no implanta. TR nunca abrevia «traductor» ni otro oficio. | P8, P19, P35 |
| VP | Sesión de primer nivel que no es CO, IM ni TR y lleva un trabajo aparte en su carpeta `diseno/vp<n>/`; no tiene fila en el registro. No es un `vuelo` de la tabla de arriba. | `.agent/rules/common/arranque_coordinadora_agnostica.md` |
| celda | Una IM o un TR con los roles que trabajan dentro. En la IM, la propia sesión revisa y un hijo, el builder, escribe. En el TR, la propia sesión dirige (triador), un hijo redacta (escritor) y otro revisa (revisor). | P30, P35 |
| builder | Rol que escribe el cambio dentro de la celda de una IM. | P30, `AGENTS.md` |
| triador, escritor | En un TR, quien dirige y quien redacta la ficha. | P35 |
| revisor | Rol que comprueba, cláusula a cláusula, lo que escribió otro modelo. | P28, P35 |
| lente | Modelo de fuera de la celda que lee una entrega y da su veredicto. Qué modelos cuentan como distintos lo dice P33. | P33, P34, `prompts/ensemble_loop.md` |
| ronda | Una lectura de todas las lentes sobre una misma versión de la entrega. En `ensemble_loop.md` «ronda» es además cada llamada a una sola lente. | P38, `prompts/ensemble_loop.md` |
| nonce | Código único que la coordinadora emite para una ronda sobre un commit y que el registro de cada lente devuelve: prueba que la lente contestó a ese encargo, no que leyera el cambio correcto. | `prompts/ensemble_loop.md` |
| puesto, panel | Puesto: la función que se asigna a un modelo y una cuenta (`im.builder`, `tr.revisor`). Panel: la lista de puestos con sus candidatos y reservas. | P31, `.agent/config/agents.json` |
| ficha | Documento (`FICHA_<id>.md`, junto al backlog) con el contrato de un ticket. No es `work_plan.md`, que es el contrato del ticket en curso en el programa con bus. | `.agent/rules/common/backlog_ficha_contract.md` |
| carril | Grado de cuidado que pide una ficha: `L`, `E`, `E-r` o `D`. Las filas `L1` a `L10` de su tabla no son los niveles de memoria `L1`, `L2`, `L3`. | P42, `.agent/rules/common/backlog_ficha_contract.md` |
| FLT | «Files Likely Touched»: las rutas que una ficha declara que va a tocar. | P1, P42 |
| DoD | «Definition of Done»: las cláusulas que tienen que cumplirse para dar el ticket por hecho. | P28 |
| alta, recibo | Alta: poner la ficha y su fila en el backlog; dar de alta una sesión es otra cosa, apuntarla en el registro. Recibo, sin más: el de admisión, la línea que escribe el programa de admisión y que deja de valer si la ficha cambia. Los otros (de integración, de relevo) se dicen con su apellido. | `.agent/rules/common/backlog_ficha_contract.md` |
| encolada | Fila que el usuario ha ordenado implantar. Dada de alta no es encolada. | `.agent/rules/common/backlog_ficha_contract.md` |
| sellada | Ficha con sus revisiones aprobadas sobre su versión final. Lo que se puede añadir después a una ficha ligera sin revisarla otra vez lo dice la sección 8 del contrato de ficha. | `.agent/rules/common/backlog_ficha_contract.md`, P34 |
| cola, puerta | Cola, sin más: los tickets encolados que esperan una IM o un TR. Cola de pruebas: la lista de entregas que esperan su prueba. Puerta: las comprobaciones que pasa cada entrega antes de entrar en el motor. | P1, P2, P17, `scripts/flight/cola_pytest.py` |
| suite canónica | La batería completa de pruebas del motor, que se corre sobre el último commit antes de publicar. Pasar la puerta no es pasar la suite. Un destino con equipo corre las suyas. | P17, `.agent/rules/common/vuelo_pilares_destinos.md` |
| corte | Dos usos; se dice cuál. De un encargo: los minutos que tiene para entregar. De un pipeline: el momento en que se congela y ya no entra nada. | P2, P43, `prompts/vuelo_pilares_templates/BRIEF_TR_PLANTILLA.md` |
| LISTO, BLOQUEO | Los dos avisos con que una sesión entrega o dice que no puede seguir. LISTO es lo que dice quien entrega, no una comprobación: la hace la coordinadora. | `.agent/rules/common/arranque_coordinadora_agnostica.md`, `prompts/vuelo_pilares_templates/BRIEF_TR_PLANTILLA.md` |
| GO | Autorización expresa del usuario para abrir un vuelo. Los avisos «GO» de relevo que aún salgan son restos y no autorizan nada. | «Regla de apertura», arriba; `.agent/rules/common/avisos_parada_vuelo.md` |
| relevo | Una sesión nueva ocupa el puesto de otra que llega al límite de contexto. | P24, P40, `prompts/t3_role_session_relief.md` |
| handoff, traspaso | Handoff: el documento que la saliente deja a la entrante en un relevo. Traspaso: en el motor, pasar a la entrante las IM y los TR que reportaban a la saliente; en un destino con equipo, el documento del relevo. | `prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md`, `.agent/rules/common/arranque_coordinadora_agnostica.md`, `.agent/rules/common/vuelo_pilares_destinos.md` |
| latido, tick | Latido: tarea programada que despierta a una sesión cada cierto tiempo, y el documento (`LATIDO_CO-<n>`) con los pasos que sigue cada vez. Tick: cada una de esas veces. | P21, P27, `prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md`, `.agent/rules/common/arranque_coordinadora_agnostica.md` |
| asentar | Dejar cerrado en T3 el hilo de una sesión que acabó o que está en pausa, sin borrarlo (`settle`). No es el asiento: la fila `ASENTADA` del registro se pone después, con el trabajo ya integrado. | P10, P24, `.agent/rules/common/arranque_coordinadora_agnostica.md` |
| roster, registro | Roster (`flight_roster.json`): quién ocupa cada puesto y qué topes rigen. Registro (`session_registry.json`): una fila por sesión y su estado; las VP no llevan. Son del motor: un destino con equipo lleva su fichero de equipo. | `docs/protocol/flight_supervision.md`, `.agent/rules/common/arranque_coordinadora_agnostica.md`, `.agent/rules/common/vuelo_pilares_destinos.md` |
| retro, bitácora | Retro: el repaso de lo hecho antes de sus pruebas completas: en el motor, de un pipeline; en un destino con equipo, de una tanda. Bitácora: el documento donde quedan sus mejoras y los problemas de coordinación. | P13, `.agent/rules/common/vuelo_pilares_destinos.md` |
| cupo | Lo que una cuenta puede gastar en cada ventana de tiempo. Se mide por lo ya gastado: «cupo alto» quiere decir que queda poco. | P7, P41 |
| destino con equipo, suelo | Destino con equipo: el que tiene su propia coordinadora. Suelo: lo que ese destino no puede quitar ni rebajar: los pilares de una lista, que solo cambia una orden del usuario que los nombre, y además los secretos, la carpeta `privada/` y los controles de escritura. | `.agent/rules/common/vuelo_pilares_destinos.md` |
| messageId | Identificador del mensaje del usuario que respalda una orden. | `.agent/rules/common/vuelo_pilares.md` |
| M, D, V | Letras de los encargos: M, la carpeta del motor; D, la del destino; V, la carpeta del vuelo. Cada encargo dice sus rutas. | `prompts/vuelo_pilares_templates/BRIEF_TR_PLANTILLA.md` |
| tanda | En un destino con equipo, el grupo de tickets que se cierra junto, con sus pruebas completas y su push. En la cola de pruebas, «tanda» es un lote de pruebas. | `.agent/rules/common/vuelo_pilares_destinos.md`, `scripts/flight/cola_pytest.py` |
| diario, equipo, normas vigentes | Los ficheros de un destino con equipo: el diario de su coordinadora, la lista de sus sesiones y el único fichero de normas que allí manda. | `.agent/rules/common/vuelo_pilares_destinos.md` |
| sha12, huella | Los 12 primeros caracteres del sha256 de un fichero o de un texto, o del identificador de un commit: dicen qué versión exacta se leyó. | `.agent/rules/common/vuelo_pilares.md`, `.agent/rules/common/vuelo_pilares_destinos.md`, `.agent/rules/common/arranque_coordinadora_agnostica.md` |

Palabras del programa que corre tickets con bus:

| Palabra | Qué es | Dónde se regula |
|---------|--------|-----------------|
| EventBus | Registro de solo añadir (`events.jsonl`) con los eventos de un ticket, entre ellos sus cambios de estado. | `bus/event_bus.py` |
| Supervisor | El programa que lee el bus y hace avanzar el ticket. | `bus/supervisor.py` |
| Manager | Rol que planifica y revisa el trabajo del builder en ese ciclo. | `AGENTS.md` |
| HumanGate | Estado `HUMAN_GATE`: el ticket se para y espera a una persona. | `bus/state_machine.py` |
| ReviewDecision | La decisión que el programa lee en la revisión del Manager y que fija el paso siguiente del ticket. También puede decir que no la entendió o que no llegó. | `bus/decision_parser.py` |
| skill_resolver | Pieza que filtra qué skills ve cada rol. | `bus/skill_resolver.py` |
| TP Check | Sección de `AUDIT_WOT-<ID>.md` que contrasta el plan con los fallos conocidos. | `skills/manager-create-work-plan/SKILL.md` |
| TURN.md | Fichero generado que dice a qué rol le toca el turno; no se edita a mano. | `.agent/rules/common/session_artifacts.md` |
| guard_paths | Control que impide escribir en rutas protegidas. | `AGENTS.md` |
| L1, L2, L3 | Niveles de la memoria: L1, las observaciones; L2, las reglas por dominio; L3, el perfil del proyecto. | `.agent/rules/common/memory_hierarchy.md` |
| microagent | Documento corto que se carga cuando aparece una palabra clave. | `agent_system/templates/microagents/onboarding.md` |

### Modos de EJECUCION multiagente: Tradicional, 4 capas, Intermedio

Ortogonal al par DISENO/DESARROLLO de arriba: dentro de una `sesion_desarrollo`, el agente puede
delegar el trabajo pesado (implementacion, revision) a `nan` via Kilo CLI en distinto GRADO. Tres
modos: **Tradicional** (Claude Code implementa y revisa el mismo), **4 capas** (Claude Code solo
orquesta y lee resumenes cortos; Manager-nan/Builder-nan/Revisor-nan hacen el trabajo pesado,
ver `prompts/agent_execution_modes.md` y el vuelo que lo origino,
`PROMPT_ARRANQUE_vuelo_limpieza_backlog_4capas_20261010.md`), e **Intermedio** (delega SOLO el
triaje/contrato de todo el lote; implementa Y revisa el mismo, sin delegar ninguna de las dos,
los tickets de blast-radius-alto -- regla dura de seguridad, nunca se delega la revision de esos
tickets aunque si se delegue su triaje). El agente PROPONE un modo por señales objetivas
(peticion explicita, disponibilidad de Kilo, blast radius con fuente verificable, tamaño del
vuelo) y el usuario confirma; se puede cambiar de modo en caliente a mitad de sesion
(`/agent-mode <modo>`, skill `agent-execution-mode`). Nucleo normativo completo y UNICO:
`prompts/agent_execution_modes.md` (skill apunta, prompt gobierna, X-09) -- **estado `frozen`**
(congelado 2026-10-11 tras 2 pasadas de bucle adversarial, 7+4 lentes independientes).

**Convencion de nombres (deliberada):** el sufijo `_design` va al FINAL del nombre de fichero, no al
principio (`..._bootstrap_design.md`, no `design_..._bootstrap.md`), aunque en ingles seria mas
normativo el adjetivo delante. Motivo: asi cada par diseno/desarrollo queda ADYACENTE al ordenar el
directorio alfabeticamente, que es como se buscan en la practica. Ergonomia sobre gramatica.

**Regla de repos:** toda operacion git del tooling (diff, log, commit) corre con `cwd=repo_motor`. El estado operativo (tickets, memoria, events) vive en `repo_destino`.

**Raiz bare:** el estado de una raiz bare del motor y su aviso de arranque se describen en `scripts/destination_context.py` (aviso `[WARN] motor_root bare`); este canon no redeclara su contenido.

**Regla de `AGENT_PROJECT_ROOT`:** el motor se invoca siempre con esta variable apuntando al `workspace_activo`. Sin ella, el motor usa modo code-only y bloquea escrituras operativas.

**Regla de aislamiento por worktree: aplica al `repo_motor` igual que al `repo_destino`.**
Con 2+ sesiones trabajando en paralelo, cada sesion que vaya a escribir CODIGO en el
`repo_motor` necesita su propio `git worktree` del motor -- exactamente la misma disciplina
que ya se exige para el `repo_destino` (ver `obs-worktree-aisla-codigo-no-estado-operativo-
ni-orquestador`, memoria portable, 2026-07-25). Trabajar directamente en el checkout principal
compartido del motor es colision de superficie aunque no haya colision de CONTENIDO (dos
sesiones pueden tocar ficheros disjuntos y aun asi interferirse: una avanza `HEAD` con sus
commits mientras la otra tiene cambios sin commitear sobre el mismo arbol). El worktree del
motor NO sustituye la higiene de esa leccion (commitear siempre, nunca `stash` para dejar
trabajo "en limbo" entre worktrees, porque `refs/stash` es GLOBAL al repo y visible desde
cualquier worktree hermano).

**Nomenclatura obligatoria del PAR de worktrees (WOT-2026-104f, 2026-10-18):** cuando una
sesion crea su `repo_motor` worktree y su `repo_destino` worktree, AMBOS deben llevar el
MISMO sufijo de rama/directorio (`<nombre-de-sesion>`), difiriendo solo en la raiz padre:

```
.t3/worktrees/<carpeta-del-repo_motor>/<nombre-de-sesion>     (repo_motor)
.t3/worktrees/<carpeta-del-repo_destino>/<nombre-de-sesion>   (repo_destino)
```

Motivo: sin esta regla, emparejar los dos worktrees de una sesion exige abrir
`motor_destination_link.json` o preguntar; con el sufijo compartido, `git worktree list`
en cualquiera de los dos repos basta para identificar la pareja a simple vista. Al crear el
par: (1) crea primero el worktree de `repo_motor` (rama `<owner>/<nombre-de-sesion>`); (2) crea
el worktree de `repo_destino` con el MISMO sufijo; (3) escribe
`<repo_destino>/.agent/config/motor_destination_link.json` apuntando `motor_root` al worktree
de (1) ANTES de lanzar o continuar la sesion -- nunca dejar que la sesion lanzada lo descubra
sola. Origen: un `t3_thread_launch` con `workspaceStrategy: worktree` solo provisiono el lado
`repo_destino` (y una vez ni eso: dejo el directorio vacio sin `git worktree add` real), dejando
a la sesion sin `prompts/` ni enlace al motor hasta que lo reconstruyo manualmente.

**Formato obligatorio de `motor_destination_link.json` (WOT-2026-104g, 2026-10-18):** las rutas
`motor_root`/`destination_root` se escriben con **forward slashes** (ruta absoluta de
Windows con `/` en vez de `\`), NUNCA con backslashes a mano -- un backslash sin escapar correctamente deja el JSON invalido, tolerado en
silencio por `local_audit.py` pero rechazado por `destination_context.py`. Verificado 2/2 de forma
INDEPENDIENTE: las dos sesiones de prueba del vuelo autonomo (`autonomo-a-20261018` y
`autonomo-b-20261018`) encontraron y corrigieron el mismo defecto sin coordinarse entre ellas --
senal de defecto sistemico del mecanismo que genera el fichero, no incidente aislado. Si generas
este fichero a mano (via Bash, por el workaround de `guard_paths` de mas arriba), usa forward
slashes o `json.dumps(..., ensure_ascii=False)` sobre un dict Python -- nunca interpoles
backslashes de Windows directamente en un heredoc o f-string.

**El lanzador debe dar el NOMBRE EXACTO de la sesion coordinadora a cada hija (2026-10-18):** un
mensaje de arranque que dice "informa a la sesion coordinadora" sin el nombre/id exacto (el que
devuelve `ListAgents`) fuerza a la hija a adivinarlo. Verificado en vivo: la sesion
`autonomo-b-20261018` envio su informe final por `SendMessage` a una sesion hermana de una prueba
ANTERIOR (nombre que aparecia en su contexto heredado) en vez de a la sesion que la habia lanzado
realmente -- el informe nunca llego. El prompt de arranque de una sesion hija SIEMPRE debe incluir
el nombre literal de la sesion lanzadora (el que esta usa para si misma, visible en su propio
`ListAgents` o conocido de antemano), nunca una descripcion ("la sesion coordinadora") que la hija
tenga que resolver por su cuenta.

**Ese nombre es una foto fija y puede caducar DESPUES de dárselo a la hija** (bucle UNI-7,
2026-10-21): la hija verifica con `ListAgents` antes de su primer `SendMessage` de informe y deja
constancia de esa verificacion. Detalle en
[nombre_coordinadora_puede_caducar](../../../docs/protocol/nombre_coordinadora_puede_caducar.md).

### Glosario de nomenclatura de ticket (WOT-2026-010a)

Nomenclatura canonica de identificadores y artefactos de ticket. "Plan" se
reserva para la familia completa; el artefacto de estrategia de un ticket es
`STRATEGY_`, no `PLAN_`.

| Termino | Descripcion |
|---------|-------------|
| `WOT-YYYY-NNNx` | **Prefijo canonico de ticket** (tres letras). Ej. `WOT-2026-010a`. Es el ID que usan generadores, validadores y bus. |
| `WP-` / `WT-` | **Legacy historico.** Prefijos de tickets antiguos (161 `WP-`, 72 `WT-`). NO se migran en masa; los consumidores los aceptan como `legacy-compat`. |
| familia / plan | El plan/familia completo, ej. `WOT-2026-009` agrupa `009a..009g`. "Plan" NUNCA designa el artefacto de un ticket individual. |
| `work_plan.md` | **Contrato operativo del ticket activo.** Una unica copia viva en `.agent/collaboration/`. Lo lee el scope gate y lo ejecuta el Builder. Sin cambio de nombre. |
| `STRATEGY_WOT-<ID>.md` | **Estrategia tecnica del ticket** (opcional). Sustituye al antiguo `PLAN_WT-<ID>.md`. Libera "PLAN" para la familia. Legacy: `PLAN_WP-*`, `PLAN_WT-*`. |
| `AUDIT_WOT-<ID>.md` | **Criterios de auditoria del ticket.** Solo cambia el prefijo `WT->WOT`. Legacy: `AUDIT_WP-*`, `AUDIT_WT-*`. |

Reglas de numeracion de altas nuevas:

- Un ID de ticket nuevo lleva una sola letra (`WOT-YYYY-NNNx`); nunca se crea
  una variante de dos o mas letras para ampliar una familia.
- Si la familia `NNN` agota las letras `[a-z]`, se asigna un `NNN` nuevo,
  nunca una doble letra.
- Las filas ya cerradas no se renumeran; las antiguas de dos letras se
  conservan como historico de solo lectura.

**REGLA: en contextos inter-ticket o inter-repo, usa el ID COMPLETO con prefijo.**
Referencia cada ticket con su identificador completo `<PREFIJO>-YYYY-NNNx` (p.ej.
`CTL-2026-008k`, `WOT-2026-020p`, `EXF-2026-007a`) en chat, commits, memoria, backlog,
work_plan y cualquier artefacto operativo. Motivo: se trabajan varios repos/destinos en
PARALELO, y cada uno tiene su propio prefijo (`CTL-`, `WOT-`, `EXF-`, ...); la forma corta
`008k` a secas es AMBIGUA -- es imposible saber a que repositorio/destino pertenece. El
numero `NNNx` solo es unico DENTRO de un prefijo+ano, no globalmente. La forma corta `008k`
solo es aceptable si el prefijo/familia ya quedo EXPLICITAMENTE desambiguado en el mismo
contexto inmediato (p.ej. tras citar `WOT-2026-009a`, referir `009b..009g` como esa familia
en el mismo parrafo); fuera de ese contexto local, siempre el ID completo.

El prefijo ademas RESUELVE el repo destino: cada destino declara su `ticket_prefix` en su
`motor_destination_link.json` / `PROJECT.md`, y el mapeo inverso prefijo->repo se deriva de
ahi (ver WOT-2026-020s: prefix-resolver + bootstrap guard). Convencion para repos NUEVOS
(sin retrofit de los existentes): sugerir el prefijo desde las iniciales del nombre (3
letras, mayusculas) y verificar unicidad contra los prefijos ya declarados antes de
adoptarlo -- la convencion sugiere, el registro (los links por-destino) resuelve.

**Clases de patron para consumidores de codigo** (archivador, pre-handoff guard,
validador de prosa, review bridge, motor_checkpoint):
- `canonical`: `STRATEGY_WOT-*`, `AUDIT_WOT-*`.
- `legacy-compat`: `PLAN_WP-*`, `PLAN_WT-*`, `AUDIT_WP-*`, `AUDIT_WT-*`. Se
  conservan con alias de transicion; eliminarlos dejaria sin archivar los
  tickets historicos.

**Prompt de auditoria de contrato:** `prompts/audit_ticket_contract.md` (renombrado
desde `audit_plan.md`; stub retirado en WOT-2026-011d). Audita el contrato/plan operativo
del ticket ANTES de Builder; no confundir con review de implementacion, bus,
cierre o publicacion.

**Generador vs historia (regla de gate, WOT-2026-010a):** la gate de
nomenclatura distingue dos usos muy distintos de un ID con prefijo legacy:

- **Generador / ejemplo vivo** (DEBE usar `WOT-`): plantillas, placeholders,
  ejemplos de comando, texto de `--help`, esquemas de formato (`source_ticket`,
  `Plan ID`, `Ticket relacionado`, `--ticket WP-...`). Crean o enseñan
  nomenclatura nueva. La gate FALLA si usan `WP-`/`WT-` sin etiqueta.
- **Historia de commit** (legacy-compat implicito, NO se reescribe): un
  comentario o docstring de la forma `# <TICKET>: <descripcion de lo que se
  hizo>` documenta en que ticket historico se realizo un cambio. Reescribirlo
  falsearia la trazabilidad. La gate lo PERMITE como legacy-compat por su forma
  (`# <TICKET>:` o referencia historica), sin marca por-linea.
- **Bloque legacy etiquetado** (legacy-compat explicito): ver
  [ticket_nomenclatura_bloque_legacy_etiquetado](../../../docs/protocol/ticket_nomenclatura_bloque_legacy_etiquetado.md).

Gate ejecutable: `scripts/check_ticket_nomenclature.py` clasifica cada hit y
falla solo ante un generador/ejemplo vivo con prefijo legacy sin etiqueta.

### Distincion critica: `.agent/collaboration/` del motor vs del destino

| Ubicacion | Rol | Contenido |
|-----------|-----|-----------|
| `repo_motor/.agent/collaboration/` | **No versionado ni distribuido por el motor** | El estado operativo vive en el `repo_destino` / `workspace_activo`; solo `_archive/` historico que el motor gitignora. Destrackeo de las 6 proyecciones: b4379a93; vigilante `check_collaboration_state_clean.py`: 23a5f2db. |
| `repo_destino/.agent/collaboration/` | **Estado operativo activo** | `work_plan.md`, `execution_log.md`, `TURN.md`, `STATE.md`, `backlog.md` con el ticket real en curso. |

**Nunca usar `repo_motor/.agent/collaboration/` como operativo.** El guard anti-drift bloquea escrituras operativas ahi sin `AGENT_PROJECT_ROOT`.
