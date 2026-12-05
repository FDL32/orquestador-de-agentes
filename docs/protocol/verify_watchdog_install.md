# Verificador de instalacion de watchdog

## Procedimiento gated (accion humana)

Estas acciones requieren permiso expreso del usuario antes de ejecutarse y su
evidencia debe quedar registrada por la coordinadora:

1. Crear la tarea entrante atada al hilo de la coordinadora. Permiso: autorizar
   el registro en el sistema de tareas. Evidencia: XML validado y recibo de la
   orden humana.
2. Borrar la tarea saliente. Permiso: autorizar la retirada de la tarea
   anterior. Evidencia: identificador de tarea y confirmacion del operador.
3. Registrar la evidencia de la rotacion. Permiso: autorizar la escritura del
   registro operativo. Evidencia: recibo JSON y hash del commit integrado.
4. Ejecutar `t3_delivery.py --verify-rotation`. Permiso: autorizar la
   comprobacion operativa final. Evidencia: salida y estado del almacen.

El verificador de este protocolo no automatiza ninguna de esas acciones. No
crea, modifica ni borra tareas, almacenes o webhooks.

## Verificacion read-only

La comprobacion usa copias fixture, nunca el almacen real ni tareas reales:

```text
python scripts/flight/verify_watchdog_install.py \
  --install-spec <install-spec.json> \
  --rotation-spec <rotation-spec.json> \
  --out <receipt.json>
```

`install-spec.json` contiene `mode`, `register`, `integrated_head`, `head` y
`task_xml`. `rotation-spec.json` contiene `db`, `incoming_task`,
`outgoing_task`, `incoming_thread` y opcionalmente `rotation_json`.

El formato del XML debe incluir `Command`, `Arguments` y `WorkingDirectory`.
El verificador comprueba que `Command` termine en `python.exe` y que los flags
de `Arguments` correspondan al modo.
La base SQLite se abre con `mode=ro`. El recibo es la unica escritura y
devuelve permiso, actor, timestamp, modo, head integrado, resultados y motivos.

Los valores sensibles no forman parte del recibo. Si un sistema externo debe
referenciar una integracion, solo se admiten los placeholders
`<T3_WEBHOOK_URL>`, `<T3_WEBHOOK_SECRET>` y `<THREAD_ID>`.

Codigo de salida: `0` verificado, `2` rechazado y `3` no verificable. Un XML,
JSON o almacen ausente o corrupto nunca produce un resultado verde.
