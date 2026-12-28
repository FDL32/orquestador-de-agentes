<!-- Marcadores declarados: {{ROL}} {{ID_PROPIO}} {{HILO_PROPIO}} {{VUELO_ID}} {{ID_SUPERVISORA}} {{HILO_SUPERVISORA}} {{ID_COORDINADORA}} {{HILO_COORDINADORA}} {{CASCADA_CONTEXTO}} {{MOTOR_ROOT}} {{FLIGHT_DIR}} {{OPS_DIR}} {{BACKLOG}} {{PYTHON}} {{POWERSHELL}} {{ROL_ROSTER}} {{LATIDO_COORDINADORA}} {{LATIDO_SUPERVISORA}} {{CADENCIA_MIN}} {{COMANDO_CUPO_OPCIONAL}} -->

# Plantilla de LATIDO

0. Identidad: eres {{ID_PROPIO}}, {{ROL}} del vuelo {{VUELO_ID}}, hilo
   {{HILO_PROPIO}}. Si eres coordinadora, tu supervisora es
   {{ID_SUPERVISORA}} ({{HILO_SUPERVISORA}}), con cascada {{CASCADA_CONTEXTO}}.
   Si eres supervisora, vigilas a {{ID_COORDINADORA}} ({{HILO_COORDINADORA}}).

1. Lee la última entrada de OPERACION_EN_CURSO propia y continúa desde ella. Remite a `docs/protocol/flight_supervision.md` seccion 2 "Autoridad"; la supervisora comprueba la regla 2 antes de declarar cualquier bloqueo por orden del usuario.

2. Si eres coordinadora, comprueba que tu supervisora está viva. Si eres
   supervisora, comprueba que la coordinadora no se ha dormido con
   `t3_thread_read runLimit=1 limit=1 maxCharsPerItem=1`.
<!-- SOLO coordinadora -->
3. Solo coordinadora: revisa implantadores vivos.
   Aplica P2 (RATIFICADA, vinculante). Antes de abrir hilos uno a uno, `scripts/flight/coordinadora_state.py` (sin argumentos; rc 3 es NO MEDIDO) da de una vez peticiones pendientes, resultados sin leer y rondas fallidas, tambien para el paso 4. No da horas: no sirve para ver una sesion dormida.

4. Solo coordinadora: revisa lentes, CONTRACT_AUDIT y Builder en segundo
   plano. El reparto de verificación
   del DoD sigue P28 (RATIFICADA, vinculante) y P29 (RATIFICADA, vinculante).
<!-- FIN SOLO coordinadora -->
5. Comprueba la rama del vuelo con `git -C {{MOTOR_ROOT}} rev-parse HEAD`.
   El HEAD autorizado es el de la última entrada de OPERACION_EN_CURSO.

6. Ejecuta el guard de roster y conserva su rc literal en el bloque de tick
   del paso 12. Las operaciones corrientes quedan registradas en {{OPS_DIR}} y
   respetan una cadencia de {{CADENCIA_MIN}} minutos.

7. Mide cupo y cuenta con `{{COMANDO_CUPO_OPCIONAL}}`. Si queda vacío o no
   hay proveedor configurado, declara «NO MEDIDO» con aviso: nunca verde
   silencioso. Si el tick saca `TAREA latido-reset`, crea o cambia esa tarea puntual en este hilo con su titulo, hora y texto literales; no uses los bloques LATIDO_RESET. Al relevar, la saliente borra la suya. Fondo: «Aviso programado de retorno de cuenta», `docs/protocol/ciclo_cuentas_madre_hija.md`.

8. En los envíos usa prefijo `mcp:`, modo queue y comprueba la entrega.

9. Contexto y relevo: En cada tick el contexto se mide con la orden ctx_tick del bloque de tick y --thread-id {{HILO_PROPIO}}: el now del tramo, no el acumulado; registra la lectura literal. Si eres supervisora, mide tambien a la coordinadora con su thread-id.
   Primero LIMITE, basta una: now del tramo mayor o igual que 500000; compactacion; cambio de transcript del hilo (el transcript empieza como «Context handoff»; compruebalo, el tick no lo detecta); o NO_MEDIDO persistente tras reintento en el mismo tick (avisa al usuario; solo coordinadora activa con una lectura valida previa; «sin asistente aun» no cuenta). La coordinadora termina el paso en curso, cierra el HANDOFF, envia RELEVO LISTO y no lanza trabajo propio nuevo.
   Si no, PREPARA con now del tramo mayor o igual que 400000: borrador del HANDOFF, no leer mas RAW enteros y siguiente coordinadora en reposo con latido inerte hasta ACTIVO; SIN Fase A ni RELEVO LISTO.
   Si no, OK. Si ctx_tick dice OK y el now del tramo cumple un umbral, manda la cifra.
   Las fases A/B las ejecuta la supervisora vigente (fuente: {{FLIGHT_DIR}}/diseno/NORMA_INTERINA_ACTOR_RELEVO_20261213.md) y solo con LIMITE persistido (limite_persistido de la generacion activa); si no hay RELEVO LISTO tras un tick, completa el HANDOFF con el ultimo borrador. Un registro DEGRADADO no es un LIMITE; sin LIMITE persistido, el silencio no dispara nada.
   Un error de cuota es BLOQUEADA_POR_CUOTA: aviso al usuario y reanudacion en el reset (P41). El contexto de la supervisora no dispara relevo. No hay GO, objetivo ni ventana de no-relevo. Ninguna cifra ni condicion leida en un ARRANQUE, HANDOFF u OPERACION anterior cambia este paso.

10. Registra cada fallo o fricción en el registro vigente del vuelo.

10b. Retro Kaizen: aplica P13 (RATIFICADA, vinculante).

11. Tiempos muertos: aplica P9 (RATIFICADA, vinculante); huecos IM/TR: `hueco-puestos`.
    Cola sin trabajo: aplica P8 (RATIFICADA, vinculante).

12. Ejecuta el bloque de tick de tu rol con `tick_latido.py`, sin otro guion ni filtrar
    su salida. Ante avisos de parada, emite órdenes con rc literal y rutas mediante los marcadores disponibles.
    <!-- SOLO coordinadora -->
    <!-- LATIDO_TICK_BLOCK_VERSION: 2 -->
    ```text
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/comms_alert.py --scan --ops-dir {{OPS_DIR}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/comms_alert.py --event <evento> --level <nivel> --what <motivo> --ops-dir {{OPS_DIR}}
    {{COMANDO_CUPO_OPCIONAL}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/flight_stall_check.py --ops-dir {{OPS_DIR}} --flight-dir {{FLIGHT_DIR}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/flight_stall_check.py --self-check --flight-dir {{FLIGHT_DIR}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/tick_trace.py --ops-dir {{OPS_DIR}} --coordinator {{ID_PROPIO}} --roster-sha12 <roster-sha12> --guard-rc <guard-rc> --quota-rc <quota-rc> --quota-summary <quota-summary>
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/check_latido_alert_wiring.py --alert --ops-dir {{OPS_DIR}} --roster-path {{FLIGHT_DIR}}/flight_roster.json --latido-file coordinadora={{LATIDO_COORDINADORA}} --latido-file supervisora={{LATIDO_SUPERVISORA}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/ctx_tick.py --project-dir <project-dir> --session-code {{ID_PROPIO}} --role coordinadora --roster-path {{FLIGHT_DIR}}/flight_roster.json --session-registry {{FLIGHT_DIR}}/session_registry.json --ops-dir {{OPS_DIR}} --marker <marker> --thread-id {{HILO_PROPIO}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/ctx_tick.py --project-dir <project-dir-supervisora> --session-code {{ID_SUPERVISORA}} --role supervisora --roster-path {{FLIGHT_DIR}}/flight_roster.json --session-registry {{FLIGHT_DIR}}/session_registry.json --ops-dir {{OPS_DIR}} --marker <marker-supervisora> --thread-id {{HILO_SUPERVISORA}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/check_roster_matches_acting_thread.py --roster-path {{FLIGHT_DIR}}/flight_roster.json --acting-thread {{HILO_PROPIO}} --role {{ROL_ROSTER}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/post_relevo_check.py --flight-dir {{FLIGHT_DIR}} --ops-dir {{OPS_DIR}} --backlog {{BACKLOG}}
    ```
    <!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->
    <!-- FIN SOLO coordinadora -->

    <!-- SOLO supervisora -->
    <!-- LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->
    ```text
    {{POWERSHELL}} {{MOTOR_ROOT}}/scripts/flight/notify_user.ps1 -Title <titulo> -Message <mensaje>
    {{COMANDO_CUPO_OPCIONAL}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/ctx_tick.py --project-dir <project-dir-coordinadora> --session-code {{ID_COORDINADORA}} --role supervisora --roster-path {{FLIGHT_DIR}}/flight_roster.json --session-registry {{FLIGHT_DIR}}/session_registry.json --ops-dir {{OPS_DIR}} --marker <marker-coordinadora> --thread-id {{HILO_COORDINADORA}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/ctx_tick.py --project-dir <project-dir> --session-code {{ID_PROPIO}} --role supervisora --roster-path {{FLIGHT_DIR}}/flight_roster.json --session-registry {{FLIGHT_DIR}}/session_registry.json --ops-dir {{OPS_DIR}} --marker <marker> --thread-id {{HILO_PROPIO}}
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/check_roster_matches_acting_thread.py --roster-path {{FLIGHT_DIR}}/flight_roster.json --acting-thread {{HILO_PROPIO}} --role {{ROL_ROSTER}}
    ```
    <!-- END LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->
    <!-- FIN SOLO supervisora -->

    <!-- SOLO coordinadora -->
    <!-- LATIDO_RESET_BLOCK_VERSION: 1 -->
    ```text
    # Activacion: mide siempre el reloj y consume las ocho claves JSON sin redefinirlas.
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/next_reset_runat.py --account <cuenta-coordinadora> --cache <cache-uso> --retorno-ventana-agotada-antes <retorno>
    # Disparo/rearme: vuelve a medir antes de rearmar el latido de este hilo.
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/next_reset_runat.py --account <cuenta-coordinadora> --cache <cache-uso> --retorno-ventana-agotada-antes <retorno>
    # Consume exactamente: medida, reloj_ventana, runAt_utc, elegible_retorno, causa, checked_at, reset_fuente, proxima_comprobacion.
    ```
    <!-- END LATIDO_RESET_BLOCK_VERSION: 1 -->
    <!-- FIN SOLO coordinadora -->

    <!-- SOLO supervisora -->
    <!-- LATIDO_RESET_BLOCK_SUPERVISORA_VERSION: 1 -->
    ```text
    # Activacion: mide el reloj de la supervisora y conserva las ocho claves JSON.
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/next_reset_runat.py --account <cuenta-supervisora> --cache <cache-uso> --retorno-ventana-agotada-antes <retorno>
    # Disparo/rearme: mide de nuevo antes de rearmar el latido del hilo supervisor.
    {{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/next_reset_runat.py --account <cuenta-supervisora> --cache <cache-uso> --retorno-ventana-agotada-antes <retorno>
    # Consume exactamente: medida, reloj_ventana, runAt_utc, elegible_retorno, causa, checked_at, reset_fuente, proxima_comprobacion.
    ```
    <!-- END LATIDO_RESET_BLOCK_SUPERVISORA_VERSION: 1 -->
    <!-- FIN SOLO supervisora -->

    En la ventana entre el congelado del motor y el push: aplica P43
    (RATIFICADA, vinculante).

    <!-- SOLO supervisora -->
    Si eres supervisora: aplica P25 (RATIFICADA, vinculante). El
    REGISTRY (`session_registry.json`) sigue siendo una petición ESCRITA a
    quien lo mantiene: no lo escribes directamente. Aplica también P24
    (RATIFICADA, vinculante) y P26 (RATIFICADA, vinculante).
    <!-- FIN SOLO supervisora -->

    Asiento de coordinadoras relevadas (paso manual aprobado por el usuario,
    mensaje 9d79ca0c-e8e5-472b-8b1d-1b4536f4dacf). En cada latido la coordinadora
    activa asienta (settle) una CO solo si cumple TODAS: (1) ya fue relevada y
    no es el ancestro: figura en `cadena_contexto` del roster en la posicion 2 o
    posterior; (2) el roster tiene al orquestador en ACTIVO (si roster, registro
    o T3 discrepan o no se leen, no se asienta); (3) su hilo no tiene turno en
    curso, tareas en segundo plano ni programadas; (4)
    `scripts/flight/drenaje_saliente.py` da rc 0 para su codigo; (5) el usuario
    no ha escrito en ese hilo en los ultimos 30 minutos. Relee justo antes y
    confirma settled=true; sus preguntas sin contestar no la retienen y se
    trasladan antes a DECISION_USUARIO_PENDIENTE y a Telegram. La supervisora
    asienta de respaldo cuando lleva 30 minutos cumpliendo las condiciones. Una
    orden de un detector no basta por si sola.

    Asiento de IM, TR y VP terminadas (automatismo, sin preguntar). En el tick
    en que una IM o TR cumple las condiciones (normalmente el de su LISTO), la
    coordinadora activa la asienta siguiendo la
    seccion "Asentar una IM, TR o VP terminada" de
    .agent/rules/common/arranque_coordinadora_agnostica.md del motor;
    un VP, solo cuando ya esta cerrado.

<!-- SOLO supervisora -->
12b. Solo supervisora: a los 6-7 minutos desde el ACTIVO, realiza una sola
    comprobacion, sin esperar un tick y sin cambiar la cadencia
    {{CADENCIA_MIN}} ni ningun umbral. Lee la ultima entrada de la OPERACION
    de {{ID_COORDINADORA}} y verifica si la primera accion de la cola declarada
    en el ACK se lanzo (un IM, TR o lente, con su id).

    Si todavia no se lanzo: envia un solo mensaje por `t3_thread_send`
    (prefijo `mcp:`, modo queue) a {{HILO_COORDINADORA}} y, tras el siguiente
    aviso, notifica al usuario; nunca la relevas sola.

12c. Solo supervisora: si existe una CONSULTA_SEGUIR_PARAR pendiente, responde
     siempre antes que el resto del latido. Lee la ultima entrada de
     OPERACION_EN_CURSO de {{ID_COORDINADORA}} y su ultimo mensaje.

     Si decide SEGUIR, responde por mensaje `SEGUIR <paso>`. Si decide PARAR,
     ejecuta `scripts/flight/stop_consult_pause.py --set --minutos <minutos>
     --consulta "<motivo>" --acting-thread {{HILO_PROPIO}}` (anade `--now
     <hora>` solo si quieres fijar una hora distinta a la actual); minutos debe
     ser <=60, y los campos obligatorios son minutos, motivo (consulta) y el
     hilo propio (acting-thread).

     En cada tick anade la orden fija literal `{{PYTHON}}
     scripts/flight/stop_consult_mode.py status --report`. El reporte describe
     modo, filas no_medido, topes y escapes de las ultimas 24h y conserva su rc
     literal; si falla, declara exactamente `NO MEDIDO`, nunca verde silencioso.

     A las 24 horas desde la activacion del modo, la supervisora entrega al
     usuario el informe A13 de WOT-2026-215b: dueno=supervisora, momento=24
     horas, destinatario=usuario.

<!-- FIN SOLO supervisora -->
12d. Regla de turno: consulta a tu supervisora con t3_thread_send a <threadId de active_roles.supervisor> con CONSULTA_SEGUIR_PARAR: <ultima accion> | <cola>, y lanza un temporizador en segundo plano de 600 s.
     Un mensaje final de cualquier sesion nunca solo anuncia un paso: siempre
     (a) lo ejecuta, (b) declara bloqueo, o (c) pregunta. Si el temporizador de
     600s despierta a la coordinadora sin respuesta, la coordinadora escribe
     `URGENTE` al usuario en su mensaje final; el segundo cierre sin respondedor
     se registra como escape. Establecer una pausa (fichero
     `stop_consult_pause.json` vigente) cuenta como respuesta valida; "sin
     respuesta" significa que ni se envio SEGUIR ni se establecio una pausa
     vigente dentro de la ventana.

13. Decide si releer el latido entero aplicando P27 (RATIFICADA, vinculante).

Reporte final: 1-3 líneas con lo medido, incluido el rc del guard y el estado
de cupo.

Pregunta al usuario (WOT-2026-141b, norma Fase 0): no uses AskUserQuestion; anota la pregunta en PREGUNTAS PARA EL USUARIO y sigue con trabajo independiente.

## Addendum del vuelo

Este bloque queda vacio por defecto. Las altas futuras conservan este esquema:

- fuente:
- dueno:
- fecha de alta:
- caducidad o ticket de promocion:
