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

<!-- ACTIVIDAD: A-01 | derivar el latido | TIPIFICADA | dueno=aqui | deuda=ninguna -->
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
     La via `--predecessor` no se usa mientras dure este ajuste interino.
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

## Monitorizacion de contexto y planificacion del relevo

- Monitorear el consumo de contexto del hilo propio en cada ciclo de latido.
- Planificar el relevo con antelacion antes de alcanzar saturacion de ventana.
- Ejecutar la rotacion mediante `scripts/flight/rotate_coordinator_real.py`.
- Consultar `docs/protocol/flight_supervision.md` para el protocolo formal.
- Mantener la directriz de backend vigente establecida para el vuelo.

<!-- ANCLAS_REMOTAS_TRANSITORIAS: las mueve el lote P4 que libere cada dueno. -->
<!-- ACTIVIDAD: A-02 | programar y deshabilitar el latido | NO_TIPIFICADA | dueno=ninguno | deuda=pendiente -->
<!-- ACTIVIDAD: A-03 | paquete de relevo ARRANQUE + HANDOFF | TIPIFICADA | dueno=prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md:1 | deuda=ninguna -->
<!-- ACTIVIDAD: A-04 | fases A/B, ACK y roster | TIPIFICADA | dueno=docs/protocol/flight_supervision.md:93 | deuda=ninguna -->
<!-- ACTIVIDAD: A-05 | traspaso R6 | NO_TIPIFICADA | dueno=ninguno | deuda=pendiente -->
<!-- ACTIVIDAD: A-06 | asiento, alta y nota en registry | PARCIAL | dueno=.agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | deuda=pendiente -->
<!-- ACTIVIDAD: A-07 | settle P24 | PARCIAL | dueno=prompts/t3_role_session_relief.md:530 | deuda=pendiente -->
<!-- ACTIVIDAD: A-08 | lanzar un IM | PARCIAL | dueno=.agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | deuda=pendiente -->
<!-- ACTIVIDAD: A-09 | lanzar un TR | PARCIAL | dueno=.agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | deuda=pendiente -->
<!-- ACTIVIDAD: A-10 | brief IM desde el borrador de un TR | NO_TIPIFICADA | dueno=ninguno | deuda=pendiente -->
<!-- ACTIVIDAD: A-11 | verificar LISTO / LISTO_PARA_INTEGRAR | PARCIAL | dueno=prompts/t3_role_session_relief.md:504 | deuda=pendiente -->
<!-- ACTIVIDAD: A-13 | alta de backlog con recibo | TIPIFICADA | dueno=prompts/backlog_admit.md:88 | deuda=ninguna -->
<!-- ACTIVIDAD: A-14 | archivar fila y enmendar ficha | NO_TIPIFICADA | dueno=ninguno | deuda=pendiente -->
<!-- ACTIVIDAD: A-15 | bucle de lentes P34, cierre, V1 | PARCIAL | dueno=prompts/ensemble_loop.md:40 | deuda=pendiente -->
<!-- ACTIVIDAD: A-16 | cupo y cambio de cuenta D5 | PARCIAL | dueno=docs/protocol/ciclo_cuentas_madre_hija.md:3 | deuda=pendiente -->
<!-- ACTIVIDAD: A-17 | vigilancia de hilos huerfanos | NO_TIPIFICADA | dueno=ninguno | deuda=pendiente -->
<!-- ACTIVIDAD: A-19 | aviso GO residual, sin puerta | TIPIFICADA | dueno=.agent/rules/common/avisos_parada_vuelo.md:224 | deuda=ninguna -->
<!-- ACTIVIDAD: A-20 | mensajeria entre sesiones | TIPIFICADA | dueno=docs/protocol/flight_supervision.md:375 | deuda=ninguna -->
<!-- ACTIVIDAD: A-21 | push, suite y congelacion | NO_TIPIFICADA | dueno=ninguno | deuda=pendiente -->
<!-- ACTIVIDAD: A-22 | retirada de disco P7 | TIPIFICADA | dueno=docs/protocol/rotacion_disco_vuelo.md:72 | deuda=ninguna -->
<!-- ACTIVIDAD: A-23 | tick_trace, stall y post_relevo | TIPIFICADA | dueno=prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md:53 | deuda=ninguna -->

<!-- ACTIVIDAD: A-24 | asentar IM, TR o VP terminada | TIPIFICADA | dueno=aqui | deuda=ninguna -->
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
