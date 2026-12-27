# Arranque Agnostico de Coordinadora (Checklist Canonico de 5 Pasos)

Referencia canonica obligatoria para cualquier coordinadora (Claude, Codex, Gemini,
OpenCode) al asumir el mando en un vuelo o tras un relevo. Garantiza disciplina
uniforme, evitando la anidacion indebida de subagentes y ejecuciones sin lentes.
Ante una actividad rutinaria, el primer paso de P32 es consultar
`prompts/vuelo_pilares_views/ACTIVITY_MAP.md`.

## Paso 1: Verificacion de identidad y rol (identidad)

Antes de operar, la sesion confirma su identidad y rol contra el flight roster:
- Comando: `python scripts/check_roster_matches_acting_thread.py --acting-thread <threadId> --role orquestador`
  (especificando `--roster-path <ruta>` si no esta en variable de entorno).
- Retorno esperado: rc 0 (coincidencia confirmada). Si el roster no existe (rc 3),
  verificar manualmente en el registro de sesiones antes de asumir el rol.
- Si retorna error o el rol no coincide (rc 1), detener la ejecucion.

## Paso 2: Activacion del latido de 15 minutos (latido)

<!-- ACTIVIDAD: A-01 | derivar el latido | TIPIFICADA | dueno=aqui | programa=scripts/flight/render_latido.py | control=scripts/flight/flight_stall_check.py#tick-fuera-de-guion | deuda=ninguna -->
Tras tomar posesion (Fase B), definir la primera accion y activar el latido:
- **Primero la plantilla (AJUSTE INTERINO hasta integrar WOT-2026-369f/387e/232k):**
  el latido se genera desde la plantilla (via 2), tambien cuando hay predecesor.
  Del predecesor solo se toman datos medidos (ids, hilos, pendientes, remisiones),
  nunca reglas ni patrones; la fuente original se lee antes del traspaso. En
  conflicto entre un documento de predecesor y la plantilla, manda la plantilla.
- **Contenido del prompt (WOT-2026-232b, 2026-11-25):** el contenido del latido se
  deriva de `prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md`, nunca se redacta
  a mano reinterpretando P2/P8/P9/P21/P27 en prosa propia (X-09, skill apunta/prompt
  gobierna). Casos:
  1. Si existe un predecesor valido (`diseno/LATIDO_CO-<n-1>_v*.md` del inmediato
     anterior en la cadena), es solo fuente de datos; el latido sale de la via 2.
     Un predecesor se considera valido solo si pasa `scripts/flight/check_latido_alert_wiring.py
     --parity --latido-file coordinadora=<ruta>` contra
     `prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md`.
     `--parity` valida solo la forma del documento: pasos, marcadores, esqueleto y addendum; no su semántica ni su wiring vivo: sin `--roster-path`, parity-only ejecuta únicamente `run_parity` y no `run_check`; el wiring vivo comprueba scripts tracked, igualdad con `HEAD` e intérprete fijado.
  2. Si no existe predecesor valido (hueco de cadena, migracion o primera
     coordinadora), y tambien si existe (via unica interina), usar
     `scripts/flight/render_latido.py --from-template` para sustituir los
     marcadores de la plantilla directamente. Sin predecesor valido, DECLARAR el
     hueco en la cabecera del documento resultante (nunca fabricar una cadena de
     predecesores retroactiva). Escribir el resultado en
     `diseno/LATIDO_CO-<n>_v*.md` antes de programar el latido.
  - La validacion del ARRANQUE es separada de la del LATIDO: usa
    `scripts/flight/check_latido_alert_wiring.py --arranque-file <ruta>` contra
    `prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md`; no sirve para validar
    un predecesor de LATIDO. No se admite una tercera via para crear el latido: queda prohibido copiarlo, sustituir sus marcadores o ejecutar un guion propio a partir del latido de otra coordinadora.
  - El prompt del `schedule_task` REMITE al documento resultante ("Sigue ENTERO
    <ruta>.md"); no copia ni reinterpreta sus pasos. Comprobacion mecanica minima
    antes de activarlo: `grep -c "Sigue ENTERO.*LATIDO_CO-" <prompt>` >= 1.
- Mecanismo: herramienta MCP `schedule_task` (servidor `t3-code`).
- Parametros requeridos:
  - `schedule`: `{"type":"interval","everyMs":900000}` (intervalo exacto de 15 min, P21).
  - `bindToCurrentThread`: `true` (el pulso retorna a este hilo de coordinacion).
- El latido actua como red de seguridad periodica (P8/P9) y debe mantenerse activo.

<!-- ACTIVIDAD: A-02 | programar y deshabilitar el latido | TIPIFICADA | dueno=aqui | programa=scripts/flight/tick_latido.py --programar | control=scripts/flight/tick_latido.py#scheduled_tasks | deuda=ninguna -->
En un relevo, el latido de los DOS puestos lo genera la supervisora que lo ejecuta, con
`render_latido.py --from-template` y el roster del momento. Cada sesion programa el suyo con
lo que imprime `tick_latido.py --programar`. Ningun paso copia ni desplaza el latido, el guion
de tick ni la tarea de la anterior. Si la plantilla no cubre algo, se escala: no se escribe un
guion.

## Paso 3: Verificacion de repositorios y contrato de backlog (repos)

Asegurar integridad de superficies antes de admitir o despachar tickets:
- Comprobar que los arboles de trabajo asignados estan limpios (`git status --porcelain` vacio).
- Ejecutar: `python scripts/check_backlog_contract.py --project-root <workspace>`
- Retorno esperado: rc 0 estricto.
- Verificar la BASE del motor asignada al vuelo y el hash sha12 de cada ficha admitida.

## Paso 4: Lanzamiento de IM y TR en hilos T3 aislados (hilos T3 aislados)

Despacho estricto de sesiones operativas de implantacion (IM) y triaje/revision (TR):
- Obligatorio: invocar `t3_thread_launch` con `workspaceStrategy` independiente
  (worktree propio y rama aislada dedicados a la sesion).
- Prohibicion expresa: NUNCA lanzar un IM o TR como subagente interno en el propio
  hilo de la coordinadora (prohibido `delegate_task` para crear sesiones IM/TR).
- Nota de celda: las sub-tareas internas propias del IM (como el builder child bajo
  P35/P36) operan dentro del hilo del IM, nunca en el hilo de coordinacion.

## Paso 5: Celda de lentes P34 multifamilia (lentes P34)

Cumplimiento estricto de los protocolos P33/P34 de revision y triaje adversarial:
- Por cada sesion de IM: someter obligatoriamente a 2 lentes independientes.
- Por cada sesion de TR: someter obligatoriamente a 2 lentes independientes.
- Regla de diversidad obligatoria (P33/P34): las 2 lentes deben pertenecer a familias
  distintas a la del autor y distintas entre si (ejemplo: DeepSeek + Qwen para sesiones
  Gemini o Claude), cubriendo laboratorios distintos. Prohibido operar con una sola familia.
- Ningun ticket puede considerarse apto para admision o integracion sin 2 lentes conformes.

<!-- ACTIVIDAD: A-03 | paquete de relevo ARRANQUE + HANDOFF | TIPIFICADA | dueno=aqui | programa=scripts/flight/gen_brief_roles.py arranque,scripts/flight/render_latido.py --handoff | control=scripts/flight/post_relevo_check.py#relevo-fuera-de-guion | deuda=ninguna -->
## Monitorizacion de contexto y planificacion del relevo

- Monitorear el consumo de contexto del hilo propio en cada ciclo de latido.
- Planificar el relevo con antelacion antes de alcanzar saturacion de ventana.
- El relevo lo hace la supervisora con `scripts/flight/paquete_relevo.py`. Los pasos,
  en este orden, son: `dia` (solo si ha cambiado el dia UTC), `preparar`, `ensayar`,
  `espera`, `fase A`, `mensaje A`, `ack`, `fase B`, `latidos`, `mensaje B`.
  `volver` se usa si no llega el ACK en plazo. `estado` dice cual toca.
- Las opciones se consultan en `--help`; la cola de pytest se pausa antes de `fase A`
  y se reanuda tras `fase B`.
- Rotar por otra via sale en el tick de la entrante como `relevo-fuera-de-guion`.
  El HANDOFF BORRADOR lo sigue escribiendo la saliente.
- Consultar `docs/protocol/flight_supervision.md` para el protocolo formal.
- Mantener la directriz de backend vigente establecida para el vuelo.

<!-- ANCLAS_REMOTAS_TRANSITORIAS: las mueve el lote P4 que libere cada dueno. -->
<!-- ACTIVIDAD: A-04 | fases A/B, ACK y roster | TIPIFICADA | dueno=docs/protocol/flight_supervision.md#El rotador versionado es `scripts/flight/rotate_coordinator_real.py`; sus datos de | programa=scripts/flight/rotate_coordinator_real.py | control=scripts/flight/post_relevo_check.py#relevo-fuera-de-guion | deuda=ninguna -->
<!-- ACTIVIDAD: A-06 | asiento, alta y nota en registry | TIPIFICADA | dueno=.agent/rules/common/t3_lanzamiento_hilos_vuelo.md### Alta y asiento de IM y TR | programa=scripts/flight/registry_ops.py alta,scripts/flight/registry_ops.py asiento,scripts/flight/registry_ops.py nota | control=scripts/flight/guiones_propios.py#guion-propio | deuda=ninguna -->
<!-- ACTIVIDAD: A-07 | settle P24 | TIPIFICADA | dueno=prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md#Asiento de coordinadoras relevadas (paso manual aprobado por el usuario, | programa=ninguno | control=ninguno | deuda=ninguna -->
<!-- ACTIVIDAD: A-08 | lanzar un IM | TIPIFICADA | dueno=.agent/rules/common/t3_lanzamiento_hilos_vuelo.md### Procedimiento | programa=ninguno | control=ninguno | deuda=ninguna -->
<!-- ACTIVIDAD: A-09 | lanzar un TR | TIPIFICADA | dueno=.agent/rules/common/t3_lanzamiento_hilos_vuelo.md### Procedimiento | programa=ninguno | control=ninguno | deuda=ninguna -->
<!-- ACTIVIDAD: A-13 | alta de backlog con recibo | TIPIFICADA | dueno=prompts/backlog_admit.md### Flujo | programa=scripts/backlog_admit_atomic.py | control=scripts/check_backlog_admission.py#BACKLOG-ADMISSION-RECIBO | deuda=ninguna -->
<!-- ACTIVIDAD: A-14 | archivar fila y enmendar ficha | PARCIAL | dueno=.agent/rules/common/session_artifacts.md#- **Cerrar un ticket es un TRASPASO entre DOS superficies, no un cambio de etiqueta** | programa=ninguno | control=scripts/flight/guiones_propios.py#guion-propio | deuda=WOT-2026-090z -->
<!-- ACTIVIDAD: A-15 | bucle de lentes P34 | TIPIFICADA | dueno=docs/protocol/sistema_agnostico_celdas_y_lentes.md#### 4.1 Lentes P34 ejecutadas por una | programa=scripts/flight/record_t3_lens.py record,scripts/ensemble_dispatch.py emit-nonce | control=scripts/flight/integrate_ticket.py#check_family | deuda=ninguna -->
<!-- ACTIVIDAD: A-16 | cupo y cambio de cuenta D5 | PARCIAL | dueno=docs/protocol/ciclo_cuentas_madre_hija.md### Deber de revivir de la coordinadora | programa=scripts/flight/quota_tick.py | control=ninguno | deuda=pendiente -->
<!-- ACTIVIDAD: A-18 | medir el contexto y avisar del relevo | TIPIFICADA | dueno=prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md#9. Contexto y relevo: | programa=scripts/flight/ctx_tick.py | control=scripts/flight/flight_stall_check.py#tick-fuera-de-guion | deuda=ninguna -->
<!-- ACTIVIDAD: A-19 | aviso GO residual, sin puerta | TIPIFICADA | dueno=.agent/rules/common/avisos_parada_vuelo.md#Las etiquetas hist | programa=scripts/flight/comms_alert.py --event | control=ninguno | deuda=ninguna -->
<!-- ACTIVIDAD: A-20 | mensajeria entre sesiones | TIPIFICADA | dueno=docs/protocol/flight_supervision.md### 6. Envios entre sesiones | programa=scripts/flight/send_with_ledger.py | control=ninguno | deuda=ninguna -->
<!-- ACTIVIDAD: A-21 | push, suite y congelacion | PARCIAL | dueno=.agent/rules/common/flight_push_policy.md##### Procedimiento minimo de cierre manual y recibo PP (WOT-2026-239z) | programa=scripts/flight/close_pipeline.py --cierre-vuelo | control=scripts/check_push_authority.py#verify_user_authorization | deuda=pendiente -->
<!-- ACTIVIDAD: A-22 | retirada de disco P7 | TIPIFICADA | dueno=docs/protocol/rotacion_disco_vuelo.md#### m-01 P7, contrato de aplicacion y dueno unico | programa=scripts/flight/retire_worktree.py,scripts/flight/p7_retire.py | control=scripts/flight/guiones_propios.py#guion-propio | deuda=ninguna -->
<!-- ACTIVIDAD: A-23 | tick_trace, stall y post_relevo | TIPIFICADA | dueno=prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md#<!-- LATIDO_TICK_BLOCK_VERSION: | programa=scripts/flight/flight_stall_check.py,scripts/flight/tick_trace.py,scripts/flight/post_relevo_check.py | control=scripts/flight/flight_stall_check.py#tick-fuera-de-guion | deuda=ninguna -->

<!-- ACTIVIDAD: A-24 | asentar IM, TR o VP terminada | TIPIFICADA | dueno=aqui | programa=ninguno | control=ninguno | deuda=ninguna -->
## Asentar una IM, TR o VP terminada

Es un automatismo (usuario 5462892d-e573-46b3-ac8e-df2fe3d827df y
6961a723-7867-49bb-95f4-936464764d3b): no se pregunta. Lo hace la coordinadora
activa en el mismo tick en que se cumplen las condiciones; si aun no, en el
siguiente. Autorizacion y topes: P10. Las CO no: P24.

Condiciones comunes:
- A: hilo con el ultimo run completado, sin turno en curso, sin tareas en
  segundo plano ni programadas, sin preguntas pendientes, sin hijos trabajando
  y sin mensajes tras el acuse del LISTO.
- B: arbol propio, si lo tiene, limpio (porcelain vacio) y con el sha12 de HEAD
  registrado; queda en custodia: no se borra antes del recibo de integracion,
  tampoco en las limpiezas de temporales.
- C: lo que falte despues tiene dueno (la coordinadora activa), disparador
  escrito y viaja en la cola del HANDOFF con su estado exacto.

Por clase:
- IM: LISTO entregado y P28 cerrado, aunque aun no este integrada. La fila del
  registry no pasa a ASENTADA hasta verificar, integrar y anotar el backlog
  (orden de P10); mientras, va en la cola como pendiente de integrar (C). Si la
  integracion falla, revalidar cupo y cuenta (P1, P10) y reabrir el hilo o
  lanzar una IM de correccion.
- TR: LISTO entregado y sus ficheros escritos en la carpeta del vuelo; aplicar
  sus ordenes queda en la cola de la coordinadora (condicion C).
- VP: solo cuando esta cerrado: entregas integradas con recibo y backlog al dia.
  No tiene fila en el registry.

Receta:
1. Por defecto NINGUN mensaje a la sesion tras su LISTO; si hace falta (orden
   pendiente), va ANTES del settle.
2. Esperar a que su turno termine.
3. Settle.
4. Releer el hilo y confirmar settled=true.
5. Asiento en el registry cuando la clase lo permita (IM y TR:
   t3_lanzamiento_hilos_vuelo.md, "Alta y asiento de IM y TR").

Todo envio posterior al settle obliga a repetir los pasos 2 a 4. Dueno del
aviso im-sin-asentar-reabierta-<codigo> (o im-sin-asentar-<codigo>, si la fila
aun no es ASENTADA) de un hilo reabierto: la coordinadora activa; espera fin de
turno y cola vacia, repite settle, relee y lo anota en su OPERACION.

## Actividades de coordinacion

Las actividades del mapa salen siempre de su documento canonico, y las dudas se
escalan (orden del usuario ea20befd-366d-42d9-86d7-15c9b10545b8, 2026-12-25). Si el
procedimiento no cubre un caso, no se escribe un guion propio ni se copia el de otra
sesion: se busca en el orden de P32 y, si no basta, se escala segun P3. Se anota y se
sigue con lo que no depende. Aqui solo se nombran las opciones que deciden algo; las
obligatorias de cada programa, en su `--help`.

<!-- ACTIVIDAD: A-05 | traspaso R6 | TIPIFICADA | dueno=aqui | programa=scripts/flight/registry_ops.py traspaso | control=scripts/flight/guiones_propios.py#guion-propio | deuda=ninguna -->
### Traspaso de sesiones en un relevo

Lo hace la coordinadora entrante cuando el roster la da por activa, con
`scripts/flight/registry_ops.py traspaso --de <saliente> --a <entrante>`:

1. Sin `--apply` no escribe: imprime las IM y TR vivas o en PAUSADA que reportan a la
   saliente y el
   `mensaje_id` del aviso de cada una. Los topes son los de P10: 2 IM y 2 TR de la
   coordinadora, que pasan a la entrante sin parar su trabajo, y 1 IM y 1 TR del puesto
   de la supervisora, que son de la supervisora nueva y conservan su orden
   (`celda_asignacion.orden.messageId`). Si salen mezcladas, se nombran solo las de la
   coordinadora con `--codigo <codigo>`, uno por sesion, y se repite el ensayo: sin
   `--codigo` ni `--puesto` se mueven todas las que reportan a la saliente. Las del
   puesto que sigan a nombre de la supervisora anterior van en otra orden, con `--de`
   la anterior, `--a` la nueva y tambien `--codigo`. Con `--codigo` hay que nombrar
   tambien las pausadas: ningun aviso dice que una se ha quedado atras.
2. Avisar a cada sesion viva, no a las que esten en PAUSADA, y registrar el envio con ese
   `mensaje_id`, segun
   `docs/protocol/flight_supervision.md`, «6. Envios entre sesiones».
3. Repetir con `--apply`, los mismos `--codigo` del ensayo y `--comms-ledger` en el
   `comms_ledger.jsonl` del vuelo o de operaciones, que son los dos que mira el aviso
   del paso 4. Sin aviso registrado lo rechaza; la excepcion es `--sin-aviso <codigo>`,
   una por sesion. Una PAUSADA va sin aviso y sin `--sin-aviso`. Tambien lo rechaza con una
   suite viva o un relevo a medias: se espera
   y se repite.
4. En el tick siguiente no debe salir `traspaso-pendiente` ni `traspaso-sin-aviso`.

<!-- ACTIVIDAD: A-11 | verificar LISTO / LISTO_PARA_INTEGRAR | TIPIFICADA | dueno=aqui | programa=scripts/flight/integrate_ticket.py --check-family | control=ninguno | deuda=ninguna -->
### Verificar un LISTO

1. Leer el LISTO y comprobar en el arbol de la IM el commit que declara, su padre, que
   no queda nada sin guardar y que el diff solo toca las rutas de la ficha.
2. Cumplir las tres condiciones de `prompts/t3_role_session_relief.md`, «Precondicion
   mecanica», y P28. El informe de la IM no es evidencia.
3. `scripts/flight/integrate_ticket.py --check-family` da rc 0. No fusiona ni escribe.

<!-- ACTIVIDAD: A-12 | integrar un IM y verificar | TIPIFICADA | dueno=aqui | programa=scripts/flight/integrate_ticket.py | control=scripts/closeout_steps/gates.py#integration_receipts | deuda=ninguna -->
### Integrar una IM

1. De una en una, sobre el arbol del vuelo limpio. Con varias en cola, antes,
   `espera_trabajo_paralelo.md`, «Varias entregas en cola».
2. Solo `scripts/flight/integrate_ticket.py`: por avance rapido o con `--cherry-pick`.
   Nunca `git merge` ni `git cherry-pick` a mano: no dejan el recibo que pide el cierre.
3. rc 0: integrada y con recibo. rc 1: no pasa; se devuelve a la IM con la salida
   literal. rc 2: no se ha podido comprobar; se resuelve lo que dice (arbol sucio,
   turno de pruebas) y se repite. Ni con rc 1 ni con rc 2 se integra por otra via. Si
    la salida dice que el HEAD ya avanzo o que hay commits ajenos en M, no se repite.
    Con el HEAD ya avanzado, se arregla lo que impidio escribir el recibo y, tras un
    avance rapido, se usa `--attest`; en los demas casos, se escala.
4. Despues, en el orden de P10: anotar el commit en la fila del backlog, asentar el
   hilo («Asentar una IM, TR o VP terminada») y, solo entonces, ASENTADA en el registro.
   La fila se archiva despues del push (A-14; usuario
   b62b22dc-eb83-4392-8248-11343a65d5a4). Avisar a las sesiones que esperaban ese commit.

<!-- ACTIVIDAD: A-17 | vigilancia de hilos huerfanos | PARCIAL | dueno=aqui | programa=scripts/flight/flight_stall_check.py | control=ninguno | deuda=pendiente -->
### Hilo huerfano

`flight_stall_check.py` da `huerfano-<clave>` cuando un hilo de primer nivel lanzado por
un agente no esta en el registro. No mira si trabaja ni si ya esta asentado.

1. Leer el hilo (`t3_thread_read`): quien lo lanzo, para que y si sigue vivo.
2. Si es una IM o un TR de este vuelo, darle de alta: «Alta y asiento de IM y TR» de
   `t3_lanzamiento_hilos_vuelo.md`. Si ya ha terminado, asentarlo sin preguntar, como
   cualquier otro («Asentar una IM, TR o VP terminada»).
3. Una VP no lleva fila en el registro: el aviso es esperado y se asienta cuando toque
   («Asentar una IM, TR o VP terminada»).
4. Una CO relevada se asienta segun P24.
5. Si no es nada de eso, no tocarlo: anotar en la OPERACION que hilo es y escalar.

<!-- ACTIVIDAD: A-25 | poner en pausa y reanudar una IM o un TR | TIPIFICADA | dueno=aqui | programa=scripts/flight/registry_ops.py asiento | control=scripts/flight/flight_stall_check.py#im-sin-asentar-pausada | deuda=ninguna -->
### Poner en pausa y reanudar una IM o un TR

Para la sesion que ha hecho todo lo que podia y espera algo de fuera: otro ticket, un
hueco o una respuesta. Una pausada no ocupa puesto (usuario
bbdb2277-a518-4b16-a79a-7d5676bb3cb4). Nunca con turno de pruebas, hijos o tareas vivos.

1. Pausar: `registry_ops.py asiento --code <codigo> --status PAUSADA --espera "<que espera>"
   [--espera-ticket <WOT-...>] --reason <motivo> --apply`. Un `--espera-ticket` por ticket.
   PARADA es otra cosa: un cierre sin entrega.
2. El arbol se conserva: la retirada automatica no toca el de una fila PAUSADA, y si no
   puede leer el registro no retira ninguno. Con la fila ya en PAUSADA, comprobada, se
   asienta el hilo en T3 (`t3_thread_organize`, `settle`); nunca antes que la fila.
3. La plaza se repone en el mismo tick (P2).
4. El tick lista las pausadas que sigan sin asentar, y avisa cuando ya se han
   integrado los tickets que esperaba o cuando lleva 24 horas. Si debe seguir en
   pausa, se renueva repitiendo el paso 1.
5. Reanudar, solo con hueco libre en su puesto dentro de los topes de P10; sin hueco,
   sigue en pausa. En este orden: desasentar el hilo en T3 (`unsettle`) y comprobar
   que ha quedado sin asentar; `registry_ops.py asiento --code <codigo> --status ACTIVA
   --reason <motivo> --apply`; comprobar que la fila dice ACTIVA; y despues el mensaje a la
   sesion. Sin `--apply` solo imprime el plan, con rc 0, y la fila sigue en pausa. Antes de
   estar ACTIVA no puede escribir en su carpeta de D. En un relevo, `traspaso` mueve
   tambien las pausadas, sin aviso; si alguna sigue a nombre de la anterior, antes de
   reanudarla: `asiento --code <codigo> --reporta-a <su dueno de ahora> --reason <motivo>
   --apply`.
6. Una pausa no acaba al reanudar, sino al asentar: causa anotada (1), causa resuelta (4),
   reanudada (5), trabajo acabado (commit, lentes, pruebas y LISTO) y «Asentar una IM, TR o
   VP terminada». Si la causa ya no se va a resolver, se cierra como FALLIDA o CANCELADA.
