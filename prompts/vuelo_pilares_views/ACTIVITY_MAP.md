<!-- ACTIVITY_MAP_GENERATOR: scripts/flight/check_pilares_views_fresh.py -->
<!-- la etiqueta la declara el ancla; la semantica no se comprueba -->
<!-- TIPIFICADAS: 22; con control: 14 -->

| id | nombre | dueno | estado | programa | control | deuda |
|---|---|---|---|---|---|---|
| A-01 | derivar el latido | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-01 | TIPIFICADA | scripts/flight/render_latido.py | scripts/flight/flight_stall_check.py#tick-fuera-de-guion | ninguna |
| A-02 | programar y deshabilitar el latido | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-02 | TIPIFICADA | scripts/flight/tick_latido.py --programar | scripts/flight/tick_latido.py#scheduled_tasks | ninguna |
| A-03 | paquete de relevo ARRANQUE + HANDOFF | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-03 | TIPIFICADA | scripts/flight/gen_brief_roles.py arranque,scripts/flight/render_latido.py --handoff | scripts/flight/post_relevo_check.py#relevo-fuera-de-guion | ninguna |
| A-04 | fases A/B, ACK y roster | docs/protocol/flight_supervision.md#El rotador versionado es `scripts/flight/rotate_coordinator_real.py`; sus datos de | TIPIFICADA | scripts/flight/rotate_coordinator_real.py | scripts/flight/post_relevo_check.py#relevo-fuera-de-guion | ninguna |
| A-05 | traspaso R6 | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-05 | TIPIFICADA | scripts/flight/registry_ops.py traspaso | scripts/flight/guiones_propios.py#guion-propio | ninguna |
| A-06 | asiento, alta y nota en registry | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md### Alta y asiento de IM y TR | TIPIFICADA | scripts/flight/registry_ops.py alta,scripts/flight/registry_ops.py asiento,scripts/flight/registry_ops.py nota | scripts/flight/guiones_propios.py#guion-propio | ninguna |
| A-07 | settle P24 | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md#Asiento de coordinadoras relevadas (paso manual aprobado por el usuario, | TIPIFICADA | ninguno | ninguno | ninguna |
| A-08 | lanzar un IM | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md### Procedimiento | TIPIFICADA | ninguno | ninguno | ninguna |
| A-09 | lanzar un TR | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md### Procedimiento | TIPIFICADA | ninguno | ninguno | ninguna |
| A-10 | brief IM desde el borrador de un TR | .agent/rules/common/t3_lanzamiento_hilos_vuelo.md#ACTIVIDAD: A-10 | TIPIFICADA | scripts/flight/gen_brief_roles.py brief-im,scripts/flight/gen_brief_roles.py brief-tr | ninguno | ninguna |
| A-11 | verificar LISTO / LISTO_PARA_INTEGRAR | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-11 | TIPIFICADA | scripts/flight/integrate_ticket.py --check-family | ninguno | ninguna |
| A-12 | integrar un IM y verificar | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-12 | TIPIFICADA | scripts/flight/integrate_ticket.py | scripts/closeout_steps/gates.py#integration_receipts | ninguna |
| A-13 | alta de backlog con recibo | prompts/backlog_admit.md### Flujo | TIPIFICADA | scripts/backlog_admit_atomic.py | scripts/check_backlog_admission.py#BACKLOG-ADMISSION-RECIBO | ninguna |
| A-14 | archivar fila y enmendar ficha | .agent/rules/common/session_artifacts.md#- **Cerrar un ticket es un TRASPASO entre DOS superficies, no un cambio de etiqueta** | PARCIAL | ninguno | scripts/flight/guiones_propios.py#guion-propio | WOT-2026-090z |
| A-15 | bucle de lentes P34 | docs/protocol/sistema_agnostico_celdas_y_lentes.md#### 4.1 Lentes P34 ejecutadas por una | TIPIFICADA | scripts/flight/record_t3_lens.py record,scripts/ensemble_dispatch.py emit-nonce | scripts/flight/integrate_ticket.py#check_family | ninguna |
| A-16 | cupo y cambio de cuenta D5 | docs/protocol/ciclo_cuentas_madre_hija.md### Deber de revivir de la coordinadora | PARCIAL | scripts/flight/quota_tick.py | ninguno | pendiente |
| A-17 | vigilancia de hilos huerfanos | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-17 | PARCIAL | scripts/flight/flight_stall_check.py | ninguno | pendiente |
| A-18 | medir el contexto y avisar del relevo | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md#9. Contexto y relevo: | TIPIFICADA | scripts/flight/ctx_tick.py | scripts/flight/flight_stall_check.py#tick-fuera-de-guion | ninguna |
| A-19 | aviso GO residual, sin puerta | .agent/rules/common/avisos_parada_vuelo.md#Las etiquetas hist | TIPIFICADA | scripts/flight/comms_alert.py --event | ninguno | ninguna |
| A-20 | mensajeria entre sesiones | docs/protocol/flight_supervision.md### 6. Envios entre sesiones | TIPIFICADA | scripts/flight/send_with_ledger.py | ninguno | ninguna |
| A-21 | push, suite y congelacion | .agent/rules/common/flight_push_policy.md##### Procedimiento minimo de cierre manual y recibo PP (WOT-2026-239z) | PARCIAL | scripts/flight/close_pipeline.py --cierre-vuelo | scripts/check_push_authority.py#verify_user_authorization | pendiente |
| A-22 | retirada de disco P7 | docs/protocol/rotacion_disco_vuelo.md#### m-01 P7, contrato de aplicacion y dueno unico | TIPIFICADA | scripts/flight/retire_worktree.py,scripts/flight/p7_retire.py | scripts/flight/guiones_propios.py#guion-propio | ninguna |
| A-23 | tick_trace, stall y post_relevo | prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md#<!-- LATIDO_TICK_BLOCK_VERSION: | TIPIFICADA | scripts/flight/flight_stall_check.py,scripts/flight/tick_trace.py,scripts/flight/post_relevo_check.py | scripts/flight/flight_stall_check.py#tick-fuera-de-guion | ninguna |
| A-24 | asentar IM, TR o VP terminada | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-24 | TIPIFICADA | ninguno | ninguno | ninguna |
| A-25 | poner en pausa y reanudar una IM o un TR | .agent/rules/common/arranque_coordinadora_agnostica.md#ACTIVIDAD: A-25 | TIPIFICADA | scripts/flight/registry_ops.py asiento | scripts/flight/flight_stall_check.py#im-sin-asentar-pausada | ninguna |
| A-26 | cruzar las entregas de la cola antes de apuntar o integrar | .agent/rules/common/espera_trabajo_paralelo.md#ACTIVIDAD: A-26 | TIPIFICADA | scripts/flight/cola_pytest.py apuntar,scripts/flight/cola_pytest.py correr,scripts/flight/integrate_ticket.py | .agent/hooks/guard_canon_first.py#pending | ninguna |
