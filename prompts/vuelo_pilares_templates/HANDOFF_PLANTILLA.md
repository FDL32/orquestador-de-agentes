<!-- Marcadores declarados: {{VUELO_ID}} {{RECEPTOR}} {{FLIGHT_DIR}} {{PYTHON}} {{MOTOR_ROOT}} {{CONSULT_MODE}} {{MANIFEST_PATH}} {{MANIFEST_SHA256}} -->

# Paquete de relevo

0. Identifica el vuelo {{VUELO_ID}} y el receptor {{RECEPTOR}}.

1. Consulta el estado firmado vigente en `{{FLIGHT_DIR}}/diseno/ESTADO_RELEVO_VIGENTE.json`.
   El paquete remite a ese estado; la identidad, autoridad, fecha y recibo
   viven allí.

   El modo de consulta vigente se lee con `{{PYTHON}}`
   `{{MOTOR_ROOT}}/scripts/flight/stop_consult_mode.py status` y queda como
   `{{CONSULT_MODE}}`. La instancia del manifiesto usa el patron portable
   `{{FLIGHT_DIR}}/diseno/MANIFIESTO_ARRANQUE_ROLES_<fecha>.md`, se materializa
   en `{{MANIFEST_PATH}}` y su SHA-256 se recomputa del fichero materializado:
   `{{MANIFEST_SHA256}}`.

2. Antes de aceptar la autoridad del relevo, el receptor verifica el estado:

   `{{PYTHON}} {{MOTOR_ROOT}}/scripts/flight/sign_relevo_state.py --verify <esa ruta>`

3. Continúa solo si la verificación termina correctamente y conserva la ruta
   del estado como referencia del relevo.

Reporte final: receptor, ruta del estado y resultado de la verificación.
