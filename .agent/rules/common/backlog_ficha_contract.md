# Contrato de ficha de backlog: redactada_por

ESTATUS: NORMA para la redaccion humana; la barrera automatica es c-14 en closeout/pre-push.

## 1. Contrato

Cada ficha de backlog debe tener una sola linea con la clave exacta `redactada_por`.
La comparacion del guard no distingue mayusculas como tolerancia, pero las fichas se escriben en minusculas.
La clave `redactada_por` usa el vocabulario `tr`, `co`, `im`.

Valores permitidos: `tr`, `co`, `im`

- `tr`: ficha redactada por una sesion de triaje TR. Exige `triador_modelo` y lineas `lente_N` con APPROVE de otros modelos (P33), una al menos de otro laboratorio.
- `co`: ficha redactada o admitida por una sesion coordinadora CO. Si es ficha ligera, cumple la seccion 8.
- `im`: ficha redactada o dirigida por una sesion implantadora IM.

El valor es el rol de la sesion que admitio o dirigio la ficha; no decide mas que eso.

## 2. Cuando se comprueba

Se comprueban las altas posteriores a `LENSES_CUTOFF_SHA`, leyendo la ficha del COMMIT DE ALTA.
Una edicion sin commitear no cuenta porque el alta debe ser reproducible desde su commit.

## 3. Causas y accion

- `clave_ausente_o_mal_escrita`: anadir o corregir la unica clave `redactada_por`.
- `clave_duplicada`: conservar una sola linea `redactada_por`.
- `valor_fuera_de_vocabulario`: corregir el valor usando el vocabulario permitido.
- `ficha_no_presente_en_commit_de_alta`: incluir la ficha en el commit que da de alta la fila.

## 4. Comprobacion antes del commit de alta

Antes de commitear el alta, ejecutar:

`python scripts/check_backlog_admission.py --check-ficha <ruta>`

`backlog_db_compare.py --emit-recibo` ejecuta esta misma comprobacion
(`check_ficha_contract`, importada, no copiada) sobre `FICHA_<id>.md` junto al
backlog, o sobre la ruta de `--ficha`, ANTES de emitir el JSON: con la ficha
ausente o no conforme sale con rc 1, sin recibo en `stdout` y con la causa en
`stderr`. Por eso la ficha se escribe primero y el recibo se emite despues.
`--sin-ficha-contrato` es una salida de emergencia con nombre explicito que
permite emitir con constancia en `stderr`, sin contaminar el JSON de `stdout`.
Para `redactada_por: tr`, `--check-ficha` y `--emit-recibo` también ejecutan
c-14 (`check_tr_lenses`) antes de aceptar o emitir; una ficha TR sin `lente_N`
o con lentes no conformes da rc 1 (sin JSON en `--emit-recibo`), mientras una
familia no resoluble da rc 2 (fail-closed, distinto de un rechazo ordinario).
Las fichas `co`/`im` no se ven afectadas y `--sin-ficha-contrato` sigue
cubriendo este caso con AVISO explícito en `stderr`.
En una ficha `tr`, `revisor:` lleva APPROVE y no es el mismo modelo que ninguna `lente_N` ni comparte con ella fichero de evidencia, y una lente es de un laboratorio distinto al del triador y al del revisor; si falta el dato, solo hay AVISO. Se comprueba al admitir, no en el pre-push.
La CLI `--check-ficha` sigue disponible para comprobar a mano, y la barrera
automatica del commit ya integrado sigue siendo closeout/pre-push
(`prepush_check.run_backlog_admission_check` y el hook del destino).

## 5. Carril de la ficha (P42)

Cada ficha nueva o revalidada debe declarar, antes del primer encabezado `##`,
una sola linea exacta `carril: <valor>` en columna 0. Los valores publicos son
`L`, `E`, `E-r` y `D`. La misma ficha debe incluir exactamente una fila para
cada clausula de la tabla `L1` a `L10`, con la celda de estado no vacia; el
contenido de esos estados lo revisa la persona responsable del carril.

Las cuatro causas mecanizadas y su accion son:

- `carril_ausente_o_mal_escrito`: anadir o corregir la unica linea exacta
  `carril:` en la cabecera, en columna 0.
- `carril_duplicado`: conservar una sola linea `carril:` en la cabecera.
- `carril_fuera_de_vocabulario`: corregir el valor a `L`, `E`, `E-r` o `D`.
- `tabla_l1_l10_incompleta`: completar, sin duplicar, las diez filas `L1` a
  `L10` y su celda de estado.

Antes de commitear el alta, ejecutar la comprobacion completa:

`python scripts/check_backlog_admission.py --check-ficha <ruta>`

El alta con recibo ejecuta la misma barrera de carril despues de
`check_ficha_contract`; si falla, no emite JSON. `--sin-ficha-contrato` sigue
siendo la unica salida de emergencia y deja un `AVISO` explicito en `stderr`.
La barrera de carril y la de c-14 son comprobaciones ortogonales, igual que en
el push, y no se mezclan.

## 6. Recibo de admisión (`admision_recibo`)

La admisión persistida usa exactamente una línea en columna 0, antes del primer
`##`:

`admision_recibo: veredicto=conforme rc=0 huella=<sha256[:12]>`

El único escritor es `backlog_db_compare.py --emit-recibo`; la línea no se
edita manualmente. La huella SHA-256 se calcula sobre el contenido UTF-8 de la
ficha excluyendo todas las líneas que empiezan por `admision_recibo:`. Una
reemisión elimina las líneas anteriores e inserta una sola, por lo que es
idempotente. `cola_apta` lee el recibo fail-closed: ausencia, duplicación,
veredicto no conforme o huella distinta implican ficha no admitida. En
consecuencia, toda ficha admitida sin recibo vigente deja de contar en la
medición IM.

La medición IM cuenta solo filas cuyo título lleva
`ENCOLADA por orden del usuario`: quien encola escribe ese texto tal cual.
No cuenta la que ya tiene una implantación que no acabó sin entregar.

## 7. Residuo de hook de push (m-06)

NORMA: un rc distinto de cero conocido de un hook de push no se difiere como residual sin ticket y dueno.
El informe del push debe nombrar ticket y dueno; si no existen, se abren antes de diferir.
La comprobacion automatica queda pendiente de ticket posterior.

## 8. Ficha ligera (P42)

Ficha ligera: la escribe la coordinadora, sin sesion de triaje. No es el camino corto: aqui la revision del codigo es la completa. Por eso admite un cambio que solo anade un rechazo; ese cambio NO puede ir por el corto (816b891a, respuesta 2).

- Condiciones, TODAS: FLT de hasta 6 rutas, pruebas incluidas; no afloja un control; no toca permisos, seguridad (credenciales, sandbox, hooks) ni borrado o reescritura de estado. **Aflojar** es hacer aceptar algo que hoy se rechaza, eximir, tolerar, callar o rebajar un aviso, subir un umbral, quitar un cableado o una prueba de rechazo, o cambiar que modelos, permisos, altas o evidencias valen. Un control que se anade conserva la prueba de que rechaza. Corregir un aviso falso tambien es callar un aviso: triaje completo; hacer configurable un umbral es duda. Duda: triaje completo.
- Revision: una, de familia de modelo distinta a la de quien escribe la ficha (P33), APPROVE sobre el sha12 final. Despues solo se anaden `revisor:`, `evidencia_revisor:`, `admision_recibo:` y la linea de Estado; cualquier otro cambio pide otra revision.
- Declaracion: `redactada_por: co`, `revisor: backend|modelo|APPROVE`, `evidencia_revisor: <informe> (sha12); ficha escrita por backend|modelo; ficha vista sha12 <x>`. `autor_modelo` y `revisor_modelo` siguen describiendo el codigo.
- La revision del codigo NO cambia. Si el ticket deja de cumplir, pasa a triaje completo.
- Medida de los 10 primeros (por orden de sello) en `<repo_destino>/.agent/collaboration/MEDIDA_FICHA_LIGERA.md`, una fila: id; inicio y sello de la ficha; alta del IM; hallazgos de la revision del codigo por culpa de la ficha (premisa o DoD falso u omitido), con numero y una linea, `0` o `NO MEDIDO`. La coordinadora anota horas al sellar y dar de alta, y hallazgos al integrar. Con 10 filas completas entrega al usuario la tabla, las medianas inicio-sello y sello-alta y el total de hallazgos, y pregunta si se mantiene; la regla sigue hasta que responda.
- LIMITE: es NORMA. Ningun control comprueba que hubo esa revision ni que se cumplen las condiciones; la admision acepta una ficha `co` sin `revisor:`.
