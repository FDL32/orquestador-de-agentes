<!-- ACTIVITY_MAP_GENERATOR: scripts/flight/check_pilares_views_fresh.py -->
<!-- ACTIVITY_UNIVERSE: mode=git ls-files; files=193 -->
<!-- ACTIVITY_SOURCE_SHA256: one hash per file containing an anchor -->
<!-- SOURCE_SHA256: .agent/rules/common/arranque_coordinadora_agnostica.md 82b01d2fe3df2fc1392a83a0a85bd6dd3bead71ffd3c2d5fb3ae111368649c85 -->
<!-- SOURCE_SHA256: .agent/rules/common/espera_trabajo_paralelo.md 3c47b01f25efe18bd78ffa7b0e2489d2c2a3c7645bd6f96d085eb0bb5b09d367 -->
<!-- SOURCE_SHA256: .agent/rules/common/t3_lanzamiento_hilos_vuelo.md fe7551a860bb37c36804433954a3ac3137a29e97628ea92bf6707309dd56c786 -->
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
| A-08 | lanzar un IM | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | TIPIFICADA | ninguna |
| A-09 | lanzar un TR | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | TIPIFICADA | ninguna |
| A-10 | brief IM desde el borrador de un TR | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:46 | TIPIFICADA | ninguna |
| A-11 | verificar LISTO / LISTO_PARA_INTEGRAR | prompts/t3_role_session_relief.md:504 | PARCIAL | pendiente |
| A-12 | integrar un IM y verificar | .agent/rules/common/espera_trabajo_paralelo.md:94 | PARCIAL | pendiente |
| A-13 | alta de backlog con recibo | prompts/backlog_admit.md:88 | TIPIFICADA | ninguna |
| A-14 | archivar fila y enmendar ficha | ninguno | NO_TIPIFICADA | pendiente |
| A-15 | bucle de lentes P34, cierre, V1 | prompts/ensemble_loop.md:40 | PARCIAL | pendiente |
| A-16 | cupo y cambio de cuenta D5 | docs/protocol/ciclo_cuentas_madre_hija.md:3 | PARCIAL | pendiente |
| A-17 | vigilancia de hilos huerfanos | ninguno | NO_TIPIFICADA | pendiente |
| A-18 | ctx_acumulado y marcado del objetivo | .agent/rules/common/espera_trabajo_paralelo.md:141 | PARCIAL | pendiente |
| A-19 | aviso GO residual, sin puerta | .agent/rules/common/avisos_parada_vuelo.md:224 | TIPIFICADA | ninguna |
| A-20 | mensajeria entre sesiones | docs/protocol/flight_supervision.md:375 | TIPIFICADA | ninguna |
| A-21 | push, suite y congelacion | ninguno | NO_TIPIFICADA | pendiente |
| A-22 | retirada de disco P7 | docs/protocol/rotacion_disco_vuelo.md:72 | TIPIFICADA | ninguna |
| A-23 | tick_trace, stall y post_relevo | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md:53 | TIPIFICADA | ninguna |
| A-24 | asentar IM, TR o VP terminada | .agent/rules/common/arranque_coordinadora_agnostica.md:115 | TIPIFICADA | ninguna |
