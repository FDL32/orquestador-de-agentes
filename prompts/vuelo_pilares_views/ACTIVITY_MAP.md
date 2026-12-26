<!-- ACTIVITY_MAP_GENERATOR: scripts/flight/check_pilares_views_fresh.py -->
<!-- ACTIVITY_UNIVERSE: mode=git ls-files; files=193 -->
<!-- ACTIVITY_SOURCE_SHA256: one hash per file containing an anchor -->
<!-- SOURCE_SHA256: .agent/rules/common/arranque_coordinadora_agnostica.md 975cefb11ad41ad99c135d8d2df943a61f0924345ede8337a0459c13664f7032 -->
<!-- SOURCE_SHA256: .agent/rules/common/t3_lanzamiento_hilos_vuelo.md c6764b027ac55013360a5c9abe34471b33981dbba37b09f62c05a26c8b6b3144 -->
<!-- la etiqueta la declara el ancla; la semantica no se comprueba -->

| id | nombre | dueno resuelto | estado | deuda |
|---|---|---|---|---|
| A-01 | derivar el latido | .agent/rules/common/arranque_coordinadora_agnostica.md:21 | TIPIFICADA | ninguna |
| A-02 | programar y deshabilitar el latido | .agent/rules/common/arranque_coordinadora_agnostica.md:58 | TIPIFICADA | ninguna |
| A-03 | paquete de relevo ARRANQUE + HANDOFF | prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md:1 | TIPIFICADA | ninguna |
| A-04 | fases A/B, ACK y roster | docs/protocol/flight_supervision.md:93 | TIPIFICADA | ninguna |
| A-05 | traspaso R6 | .agent/rules/common/arranque_coordinadora_agnostica.md:171 | TIPIFICADA | ninguna |
| A-06 | asiento, alta y nota en registry | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:26 | TIPIFICADA | ninguna |
| A-07 | settle P24 | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md:107 | TIPIFICADA | ninguna |
| A-08 | lanzar un IM | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | TIPIFICADA | ninguna |
| A-09 | lanzar un TR | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:3 | TIPIFICADA | ninguna |
| A-10 | brief IM desde el borrador de un TR | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md:51 | TIPIFICADA | ninguna |
| A-11 | verificar LISTO / LISTO_PARA_INTEGRAR | .agent/rules/common/arranque_coordinadora_agnostica.md:195 | TIPIFICADA | ninguna |
| A-12 | integrar un IM y verificar | .agent/rules/common/arranque_coordinadora_agnostica.md:204 | TIPIFICADA | ninguna |
| A-13 | alta de backlog con recibo | prompts/backlog_admit.md:54 | TIPIFICADA | ninguna |
| A-14 | archivar fila y enmendar ficha | .agent/rules/common/session_artifacts.md:32 | PARCIAL | WOT-2026-090z |
| A-15 | bucle de lentes P34 | docs/protocol/sistema_agnostico_celdas_y_lentes.md:89 | TIPIFICADA | ninguna |
| A-16 | cupo y cambio de cuenta D5 | docs/protocol/ciclo_cuentas_madre_hija.md:86 | PARCIAL | pendiente |
| A-17 | vigilancia de hilos huerfanos | .agent/rules/common/arranque_coordinadora_agnostica.md:222 | PARCIAL | pendiente |
| A-18 | medir el contexto y avisar del relevo | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md:36 | TIPIFICADA | ninguna |
| A-19 | aviso GO residual, sin puerta | .agent/rules/common/avisos_parada_vuelo.md:224 | TIPIFICADA | ninguna |
| A-20 | mensajeria entre sesiones | docs/protocol/flight_supervision.md:371 | TIPIFICADA | ninguna |
| A-21 | push, suite y congelacion | .agent/rules/common/flight_push_policy.md:69 | PARCIAL | pendiente |
| A-22 | retirada de disco P7 | docs/protocol/rotacion_disco_vuelo.md:72 | TIPIFICADA | ninguna |
| A-23 | tick_trace, stall y post_relevo | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md:53 | TIPIFICADA | ninguna |
| A-24 | asentar IM, TR o VP terminada | .agent/rules/common/arranque_coordinadora_agnostica.md:119 | TIPIFICADA | ninguna |
| A-25 | poner en pausa y reanudar una IM o un TR | .agent/rules/common/arranque_coordinadora_agnostica.md:237 | PARCIAL | WOT-2026-599c |
