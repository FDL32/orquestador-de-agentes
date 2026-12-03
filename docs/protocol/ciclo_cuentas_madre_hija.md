# Ciclo de cuentas de workers IM/TR (v2)

Contrato del ciclo v2: la coordinadora decide y ejecuta los movimientos de los workers; la supervisora verifica el resultado y avisa si persiste una parada.

## Sujeto, ejecutora y supervisora

El sujeto vigente son los hilos Claude de IM y TR del vuelo, denominados
workers. La ejecutora es la coordinadora, que corre en `brabander`; la
supervisora no es sujeto ni ejecutora: verifica los cambios de cuenta, los
retornos y la reanudación de hilos.

La decisión de usuario `a299fd8b` (D5, 2026-11-27) fija la regla: IM y TR
permanecen en `alvarovans` hasta que se agote la ventana de cinco horas o la
semanal. Solo entonces la coordinadora los mueve a `brabander`. D5 sustituye
para IM y TR los puntos 3, 4 y 6 de P7
(`NORMA_CUENTA_DEFINITIVA_20261105.md`); siguen vigentes el retorno al reset
más 60 segundos cuando la ventana agotada baja de la cuota de retorno y la
verificación de la supervisora.

La ventana semanal también se mueve a `brabander`. Los porcentajes intermedios
no ordenan un cambio de cuenta: el ciclo sale únicamente al agotarse o cuando
un evento externo observa el límite.

La orden del usuario de 2026-12-03 (messageId
`2d4c5729-cef1-488e-a5b2-727cac2d3690`) retira la prohibición de P41 punto 5 /
P-1.3: cuando una lente o un subagente Claude sea la opción aplicable, consume
primero `alvarovans` y después `brabander`. La coordinadora y la supervisora
siguen en `brabander`, y el ciclo de IM/TR no cambia.

## Máquina v2

El estado inicial tiene `version: 2`, sujeto `workers_im_tr`, ejecutor
`coordinadora`, `workers_en_refugio: false` y `parados_pendientes: false`.
También conserva los cinco campos `revisor_im_*` y sus valores por defecto.
No se migra automáticamente el estado anterior: un estado con versión 1 es
inválido, se informa con `rc 9`, acción `NONE`, y no se escribe aunque se use
`--guardar`. La coordinadora debe empezar el ciclo v2 con una ruta nueva.

Los vivos se mueven entre turnos, nunca a mitad de turno (P-1.5). Mientras el
estado v2 tenga `agotada` fijada, las altas nuevas de IM y TR se resuelven con
`resolver_asignacion.py --cuentas-agotadas alvarovans` (WOT-2026-241a).

## Eventos

| Evento | Efecto en el estado y en la siguiente decisión |
| --- | --- |
| `limite` | Fija `agotada` en `5h`. |
| `limite_semanal` | Fija `agotada` en `semanal`. |
| `worker_parado` | Fija `parados_pendientes`; si aún no hay agotamiento, selecciona la ventana observada. |
| `workers_en_refugio` | Registra el movimiento a `brabander` y programa reset más 60 si existe una ventana agotada. |
| `workers_reanudados` | Limpia `parados_pendientes` después de verificar los hilos. |
| `workers_en_preferida` | Registra el retorno, limpia agotamiento, wake, reintentos, motivo y `workers_en_refugio`. |
| `revisor_im_en_refugio` / `revisor_im_en_preferida` | Conserva la cuenta y el timestamp del relevo o retorno del revisor IM. |
| `revisor_im_fase_a` … `revisor_im_fase_d` | Conserva la fase declarada del revisor IM. |

Los eventos retirados del ciclo v1 se consideran desconocidos y la CLI termina
con `rc 2`.

## Acciones

| Acción | Ejecutor | `reanudar_parados` | Uso |
| --- | --- | --- | --- |
| `NONE` | - | `false` | No hay movimiento seguro que ordenar. |
| `ESPERAR` | - | `false` | El wake o el reset todavía no permite actuar. |
| `MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR` | coordinadora | `true` | Mueve todos los workers a `brabander` por agotamiento y fija el wake. |
| `REINTENTAR_DESPERTAR` | coordinadora | `false` | Reintenta después de 120 segundos, hasta cinco veces. |
| `AVISAR_RESET_NO_OBSERVADO` | coordinadora | `false` | No existe el reset requerido o agotó los reintentos. |
| `MOVE_WORKERS_PREFERIDA` | coordinadora | `true` | Devuelve todos los workers a `alvarovans` en un solo paso. |
| `REVIVIR_WORKERS_PARADOS` | coordinadora | `true` | Reanuda los hilos parados mientras el latch esté pendiente. |
| `REFUGIO_AGOTADO_CON_WORKERS` | coordinadora | `false` | `brabander` está agotada mientras los workers siguen allí. |
| `AMBAS_AGOTADAS` | coordinadora | `false` | Las dos cuentas están agotadas; se suspende el despacho. |
| `DESPERTAR_NO_EJECUTADO` | coordinadora | `false` | El wake pasó sin que se ejecutara el movimiento esperado. |
| `ABORTAR_CICLO_Y_AVISAR` | coordinadora | `false` | El roster medido difiere del roster guardado. |

La decisión se evalúa en este orden: eventos; lectura no numérica; roster;
ambas cuentas agotadas; refugio agotado con workers; agotamiento de preferida;
workers parados en refugio; wake, reintentos y retorno; y movimiento manual.
No hay una fase intermedia de cambio: al despertar con saldo de la ventana
agotada se emite `MOVE_WORKERS_PREFERIDA` en un único paso.

Con agotamiento de cinco horas, una cuota semanal alta no bloquea el retorno mientras no llegue al 100 por ciento (por ejemplo, 97, cubierto por `test_c06_latch_semanal_y_retorno_tardio`). Si la ventana semanal llega al 100 por ciento (agotamiento terminal) mientras se espera el reset de cinco horas, la identidad de agotamiento pasa a `semanal` y el despertar se reprograma al reset semanal más 60 segundos; en ese caso se aplica el latch semanal.
Un movimiento manual desde refugio requiere saldo preferido: la cuota de cinco
horas debe estar por debajo de la cuota de retorno y la ventana semanal no debe
estar agotada.

## Deber de revivir de la coordinadora

Toda acción de movimiento con `reanudar_parados: true` obliga a la coordinadora
a ejecutar estos cinco pasos:

1. Listar los hilos Claude de IM y TR del vuelo con estado `failed` o
   `interrupted` por límite mediante `t3_thread_list` con `settled: false`.
   Un hilo `completed` o `cancelled` no se revive.
2. Configurar cada hilo en la cuenta destino de la acción, manteniendo el mismo
   modelo: `claudeAgent` para `brabander` y `claudeAgent_alvarovans` para
   `alvarovans`.
3. Reanudar cada hilo con `t3_thread_send` en modo `queue`.
4. Verificar en el siguiente run `providerInstanceId` y estado de cada hilo.
5. Registrar `workers_en_refugio` o `workers_en_preferida`,
   `workers_reanudados` y la entrada correspondiente en la
   `OPERACION_EN_CURSO` de la coordinadora; el guard conserva también la
   evidencia durable del tick.

La supervisora verifica en su latido que ningún worker Claude parado por límite
quede sin atención con `parados_pendientes` falso. Si persiste, avisa primero a
la coordinadora y después al usuario.

## Aviso programado de retorno de cuenta

Orden de usuario `7c1ff621-a7f1-4b98-bc16-f9561f618fc9` (2026-12-02). El latido
periodico no basta para el retorno: detecta la renovacion con retraso.

El aviso sirve solo para pasar a `alvarovans` los IM y TR que esten vivos
(orden `b3b445dd-53aa-4000-912e-ddc32a389501`). No es motivo para aplazar
lanzamientos: un hueco libre se ocupa en cuanto aparece, en la cuenta que
corresponda en ese momento. El aviso no pone en espera ningun trabajo.

1. Mientras haya workers en `brabander` por agotamiento de `alvarovans`, la
   coordinadora mantiene una tarea programada puntual ligada a su hilo
   (`schedule_task` con `schedule.type` igual a `once` y `bindToCurrentThread`)
   entre uno y dos minutos despues del reset medido de la ventana agotada
   (`despertar_en` del estado v2). La crea en el mismo turno en que registra
   `workers_en_refugio`, o en el primer tick que encuentre refugio sin una
   tarea puntual futura.
2. Al despertar mide el cupo con el guard y con las lineas de cupo del tick.
3. Si `alvarovans` esta renovada (por debajo de la cuota de retorno de P41),
   mueve a `claudeAgent_alvarovans`, con el mismo modelo y entre turnos
   (P-1.5, nunca interrumpiendo un turno), los IM y TR vivos que esten en
   `claudeAgent`, aplica el deber de revivir y registra
   `workers_en_preferida`.
4. Si no esta renovada, o la lectura no trae dato numerico, no la da por
   renovada: informa al usuario de la hora nueva, o de que no se pudo medir, y
   programa otro aviso (o aplica `REINTENTAR_DESPERTAR`).
5. En un relevo, la tarea queda ligada al hilo de la saliente: la entrante crea
   la suya y la saliente borra la anterior.

## Límite del refugio y cableado

`brabander` es el refugio operativo de la coordinadora y de la supervisora. Si
`brabander` se agota mientras los workers están allí se emite
`REFUGIO_AGOTADO_CON_WORKERS`. Si también está agotada `alvarovans`, la acción
es `AMBAS_AGOTADAS`: la coordinadora suspende el despacho y avisa al usuario,
conforme a P-1.6.

El guard v2 aún requiere el cableado e-01: acto posterior de la coordinadora
en el paso 7 de su latido. Ese acto debe ejecutar el guard con una ruta de
estado v2 nueva y registrar acción, ejecutor y `reanudar_parados`. La
supervisión posterior comprueba el mismo registro.

## Cache y operación segura

La tolerancia de Fase C permite esperar con resets preferidos nulos o metadata
preferida antigua solo si `workers_en_refugio` es verdadero, `agotada` es
`semanal` y `despertar_en` es numérico y futuro. `brabander` debe conservar
datos numéricos, resets válidos y `checked_at` fresco. Si falta cualquiera de
esas condiciones, la CLI falla cerrado con `rc 9`.

El guard no edita el estado detenido de un vuelo ni realiza migraciones
automáticas. Toda prueba debe usar estado, cache y roster dentro de un
directorio temporal.

## Tabla histórica v1 → v2 (no es contrato vigente)

La siguiente tabla queda solo como trazabilidad del diseño retirado. Los
términos y acciones de la columna v1 no describen sujetos, ejecutores ni
reglas vigentes.

| Elemento histórico | v1 madre/hija | v2 workers IM/TR |
| --- | --- | --- |
| Sujetos | MADRE supervisora e HIJA coordinadora | workers como sujeto; coordinadora como ejecutora |
| Estado de ubicación | `madre_en_refugio`, `hija_en_refugio` | `workers_en_refugio` |
| Retorno | `secuencia_retorno`, dos movimientos | retorno en un paso y evento `workers_en_preferida` |
| Criterio de salida | proyección, remanente y punto de 95 | agotamiento de la ventana observada |
| Acciones | `MOVE_MADRE_REFUGE`, `MOVE_HIJA_REFUGE_Y_PROGRAMAR_DESPERTAR`, `MOVE_HIJA_PREFERIDA`, `MOVE_MADRE_PREFERIDA` | acciones v2 de la tabla anterior |
| Ejecutor | `madre` o `hija` | `coordinadora` en toda acción operativa |
| Compatibilidad | estado v1 aceptado y completado | estado v1 inválido, sin migración |
