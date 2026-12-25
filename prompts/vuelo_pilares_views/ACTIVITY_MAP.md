<!-- ACTIVITY_MAP_GENERATOR: scripts/flight/check_pilares_views_fresh.py -->
<!-- ACTIVITY_UNIVERSE: mode=git ls-files; files=193 -->
<!-- ACTIVITY_SOURCE_SHA256: one hash per file containing an anchor -->
<!-- SOURCE_SHA256: .agent/rules/common/arranque_coordinadora_agnostica.md fb8a4db41305b423d4228f7e61f464b4b39e1a014f3f15f952a35da1ef9e6b6f -->
<!-- SOURCE_SHA256: .agent/rules/common/espera_trabajo_paralelo.md bec10063f96ae8f37f72660eab7205c163c322ee59d8d4a8303c88e0ac806058 -->
<!-- la etiqueta la declara el ancla; la semantica no se comprueba -->

| id | nombre | dueno resuelto | estado | deuda |
|---|---|---|---|---|
| A-01 | derivar el latido | .agent/rules/common/arranque_coordinadora_agnostica.md:21 | TIPIFICADA | ninguna |
| A-02 | programar y deshabilitar el latido | ninguno | NO_TIPIFICADA | pendiente |
| A-03 | paquete de relevo ARRANQUE + HANDOFF | prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md:1 | TIPIFICADA | ninguna |
| A-04 | fases A/B, ACK y roster | docs/protocol/flight_supervision.md:93 | TIPIFICADA | ninguna |
| A-05 | traspaso R6 | ninguno | NO_TIPIFICADA | pendiente |
| A-06 | asiento, alta y nota en registry | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | PARCIAL | pendiente |
| A-07 | settle P24 | prompts/t3_role_session_relief.md:530 | PARCIAL | pendiente |
| A-08 | lanzar un IM | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | PARCIAL | pendiente |
| A-09 | lanzar un TR | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | PARCIAL | pendiente |
| A-10 | brief IM desde el borrador de un TR | ninguno | NO_TIPIFICADA | pendiente |
| A-11 | verificar LISTO / LISTO_PARA_INTEGRAR | prompts/t3_role_session_relief.md:504 | PARCIAL | pendiente |
| A-12 | integrar un IM y verificar | .agent/rules/common/espera_trabajo_paralelo.md:85 | PARCIAL | pendiente |
| A-13 | alta de backlog con recibo | prompts/backlog_admit.md:88 | TIPIFICADA | ninguna |
| A-14 | archivar fila y enmendar ficha | ninguno | NO_TIPIFICADA | pendiente |
| A-15 | bucle de lentes P34, cierre, V1 | prompts/ensemble_loop.md:40 | PARCIAL | pendiente |
| A-16 | cupo y cambio de cuenta D5 | docs/protocol/ciclo_cuentas_madre_hija.md:3 | PARCIAL | pendiente |
| A-17 | vigilancia de hilos huerfanos | ninguno | NO_TIPIFICADA | pendiente |
| A-18 | ctx_acumulado y marcado del objetivo | .agent/rules/common/espera_trabajo_paralelo.md:132 | PARCIAL | pendiente |
| A-19 | aviso GO residual, sin puerta | .agent/rules/common/avisos_parada_vuelo.md:224 | TIPIFICADA | ninguna |
| A-20 | mensajeria entre sesiones | docs/protocol/flight_supervision.md:375 | TIPIFICADA | ninguna |
| A-21 | push, suite y congelacion | ninguno | NO_TIPIFICADA | pendiente |
| A-22 | retirada de disco P7 | docs/protocol/rotacion_disco_vuelo.md:72 | TIPIFICADA | ninguna |
| A-23 | tick_trace, stall y post_relevo | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md:53 | TIPIFICADA | ninguna |
| A-24 | asentar IM, TR o VP terminada | .agent/rules/common/arranque_coordinadora_agnostica.md:117 | TIPIFICADA | ninguna |
