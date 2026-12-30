# Manifiesto de arranque por rol

## A) Propósito

Plantilla versionada en el motor para el arranque frío de los roles CO, TR e IM.
La instancia por vuelo se genera desde esta plantilla y localiza los artefactos
obligatorios y la expansión de memoria de cada paquete.

## B) Contrato de expansión de placeholders

- `<motor>` = ruta de la worktree activa del motor (p.ej. `<raiz_worktrees>/orquestador_de_agentes/<worktree-del-rol>`)
- `<flight>` = ruta del vuelo activo dentro del workspace destino (p.ej. `<workspace_destino>/.agent/runtime/flight/<vuelo-id>`)
- `<fecha>` = `YYYYMMDD` del día UTC de generación, obtenido en UTC en el momento de generar; no es el nombre del vuelo ni del ticket.
- Ejemplo de instancia: `<flight>/diseno/MANIFIESTO_ARRANQUE_ROLES_<fecha>.md`

- La ruta de referencia es determinista por dia UTC y usa exactamente el patron
  de instancia indicado arriba.
- El `sha256` de referencia se recomputa siempre a partir del fichero
  materializado; nunca se copia desde una plantilla, un paquete o una instancia
  anterior.
- Solo puede existir una instancia a la vez; esta restriccion remite a la
  decision D-1 de `FICHA_WOT-2026-369b.md` y no fija aqui su DoD.

Todas las rutas citadas llevan prefijo `<motor>/` o `<flight>/` y son absolutas
tras expandir el placeholder.

## C) Precedencia

1. El estado firmado vigente manda sobre cualquier estado citado en plantillas o instancias.
2. Este manifiesto fija rutas y recall y no fija HEAD.
3. Los marcadores de HEAD histórico de las plantillas son evidencia fechada, jamás autoridad.
4. Los `ARRANQUE_CO-*` y `HANDOFF_CO-*` instanciados son registro histórico.

Si manifiesto y ARRANQUE discrepan en estado, manda el estado firmado; en rutas,
manda el manifiesto.

## D) estado firmado vigente

- Ruta: `<flight>/diseno/ESTADO_RELEVO_VIGENTE.json` - DECLARADO COMO: **NO EXISTE** (medido 2026-11-21, `Test-Path False`); es la RUTA ESTABLE que crea el primer `python scripts/flight/sign_relevo_state.py --emit --out <ruta>` y que renueva `--select-vigente`; la valida `python scripts/flight/sign_relevo_state.py --verify <ruta>`. NUNCA citarla como válida hasta entonces.
- Comando de verificación real: `python scripts/flight/sign_relevo_state.py --verify <ruta>`
- Comando de emisión: `python scripts/flight/sign_relevo_state.py --emit --out <ruta>`
- Campos consumidos, exactamente: `identidad`, `autoridad`, `fecha_utc`, `recibo`, `comando_verificacion`.

## E) Resumen de roles

| rol | recall obligatorio |
|---|---|
| CO | `python scripts/memory_context.py --recall --query "supervision de vuelo y relevo"` |
| TR | `python scripts/memory_context.py --recall --query "triaje y admision de backlog"` |
| IM | `python scripts/memory_context.py --recall --query "implantacion y contrato del Builder"` |

## F) Paquetes por rol
no pasar runtimeMode a delegate_task/t3_thread_launch/create_threads al lanzar lentes o subagentes; el material de las lentes vive dentro del worktree propio de la sesion, en ruta relativa

### CO

bootstrap es indice, no corpus completo. Expande el recall obligatorio antes de
operar y usa esta tabla como inventario mínimo del paquete CO.

| artefacto | ruta | nota |
|---|---|---|
| autoridad de órdenes | `<motor>/docs/protocol/flight_supervision.md` | Existe; autoridad de órdenes. |
| pilares aplicables | `<motor>/prompts/vuelo_pilares_views/vista_CO.md` | Existe; vista de pilares aplicables a CO. |
| estado de relevo | `<flight>/diseno/ESTADO_RELEVO_VIGENTE.json` | **NO EXISTE**; medido 2026-11-21, se genera en cada relevo. |
| operación en curso | `<flight>/diseno/OPERACION_EN_CURSO_<CO>.md` | Existe; registro operativo, patrón medido. |
| arranque CO | `<flight>/diseno/ARRANQUE_<CO>_<fecha>.md` | Existe; ejemplo `ARRANQUE_CO-141_20261120.md`. |
| handoff entre CO | `<flight>/diseno/HANDOFF_CO-<n>_a_CO-<n+1>_<fecha>.md` | Existe; ejemplo `HANDOFF_CO-140_a_CO-141_20261120.md`. |
| plantilla de handoff | `<motor>/prompts/vuelo_pilares_templates/HANDOFF_PLANTILLA.md` | Existe. |

### TR

bootstrap es indice, no corpus completo. Expande el recall obligatorio antes de
triage y usa esta tabla como inventario mínimo del paquete TR.

| artefacto | ruta | nota |
|---|---|---|
| brief TR | `<flight>/diseno/BRIEF_TR_<detalle>_<fecha>.md` | Existe; ejemplos `BRIEF_TR_MEMORIA_20261120.md` y `BRIEF_triaje_TR25_TR26_pasada2_20261109.md`. |
| plantilla de brief TR | `<motor>/prompts/vuelo_pilares_templates/BRIEF_TR_PLANTILLA.md` | Existe; contrato de marcadores `{{BASE_MEDIDA}}`/`{{ID_LIBRE}}` y resto, distinta de `BRIEF_TR_DOC_PLANTILLA.md` (alineacion documental de cierre de vuelo, otro contrato). |
| carril de la ficha | <motor>/prompts/vuelo_pilares_views/vista_TR.md | Pilar del carril (P42): toda ficha nueva o revalidada declara carril (L, E, E-r o D) con la tabla L1-L10 medida; se comprueba con python <motor>/scripts/check_backlog_admission.py --check-ficha <ficha> (rc 0). |
| backlog vivo | `<flight>/../../../collaboration/backlog.md` | Existe; resuelve al backlog del workspace. |
| prompt de triaje | `<motor>/prompts/backlog_triage.md` | Existe. |
| prompt de admisión | `<motor>/prompts/backlog_admit.md` | Existe. |
| protocolo de findings | `<motor>/prompts/_shared/finding_triage_protocol.md` | Existe; ruta real. |
| recibos de alta | `<flight>/backlog_admission_recibos_fixed/` | Existe; recibos de alta. |
| pilares aplicables | `<motor>/prompts/vuelo_pilares_views/vista_TR.md` | Existe; vista de pilares aplicables a TR. |

### IM

bootstrap es indice, no corpus completo. Expande el recall obligatorio antes de
implantar y usa esta tabla como inventario mínimo del paquete IM.

| artefacto | ruta | nota |
|---|---|---|
| brief IM | `<flight>/diseno/BRIEF_IM_<TICKET>_<fecha>.md` | Plantilla canónica: `prompts/vuelo_pilares_templates/BRIEF_IM_PLANTILLA.md`; existe una instancia por vuelo. |
| contrato de lanzamiento Builder | `<motor>/prompts/orchestrator_launch_builder.md` | Existe; contrato de invocación y entrega del Builder. |
| relevo de sesión | `<motor>/prompts/t3_role_session_relief.md` | Existe; alivio y relevo de sesión. |
| jerarquía de memoria | `<motor>/.agent/rules/common/memory_hierarchy.md` | Existe; arquitectura de memoria para expansión. |
| instancia del manifiesto | `<flight>/diseno/MANIFIESTO_ARRANQUE_ROLES_<fecha>.md` | **NO EXISTE** hasta que se genere. |
| pilares aplicables | `<motor>/prompts/vuelo_pilares_views/vista_IM.md` | Existe; vista de pilares aplicables a IM. |

## G) Protocolo por rol (bloques B a H, v2 2026-12-04, WOT-2026-088s)

Las letras B a H de este bloque son del protocolo por rol citado abajo y NO corresponden a las secciones A) a F) de arriba (distinta numeracion, distinto proposito); se conservan sin renombrar.

## B. Comunes
R1. Los resultados van a fichero y se pasa ruta y sha12, nunca el contenido (excepcion: la lente de solo texto).
R2. Salidas de comandos recortadas. Excepcion: un contrato citado se lee ENTERO.
R3. Sin sondeos: enumera el trabajo avanzable o anota la espera, y despierta el aviso.
R4. Encargo cerrado. A lentes y V1: prompts/_shared/encargo_corto_template.md (respuesta SI/NO/NO VERIFICABLE).
    A quien escribe: ficheros, requisitos y comandos focales; respuesta de 300 palabras como maximo. NO se usa
    la plantilla corta para encargar codigo o fichas.

## C. Quien DIRIGE (TR: DeepSeek; IM: segun asignacion vigente)
1. Lee la ficha y solo extractos de los ficheros declarados.
2. UN encargo completo a quien escribe: ficheros, requisitos y comandos focales. Las pruebas de una ficha con mas de 12
   criterios van aparte, en encargos de 12 como mucho, uno detras de otro.
3. Comprobaciones sin modelos (prompts/ensemble_loop.md s.3.6) antes de gastar lentes.
4. Revisiones y pasada de paquete A LA VEZ, mismo commit y mismo nonce; corregir una vez; si hay cambios, ronda nueva
   completa. Tope P38: 3 rondas con CHANGES por ticket.
5. Turnos: en el IM (quien dirige, segun asignacion vigente), base 110 por entrega (medida dirigiendo Claude Sonnet) y bajar un 20 % por pasos con datos. En el TR (dirige
   DeepSeek) NO hay base: se mide y no se fija objetivo hasta tener datos del piloto D6.

## D. Quien ESCRIBE (Codex)
Encargo unico, salvo las pruebas que se encargan por partes. Devuelve el cambio y un resumen de 300 palabras como maximo.
Las correcciones, en su misma sesion. Pruebas focales por fichero entero; nunca --level all. Si Codex se agota, el refugio ya configurado (Claude Sonnet).

## E. REVISOR - dueno unico de la matriz (P28)
Matriz requisito por requisito sobre la version final. En el TR: hilo Claude CORTO, objetivo 20 a 30 turnos, leyendo solo
las lineas citadas; si pasa de 30 lo declara con motivo. En el IM es quien dirige.

## F. LENTES
Veredicto en la primera linea; hallazgos con fichero y linea; NO VERIFICABLE cuando no pueda comprobar; no afirmar
ejecuciones que no hizo. Una base gratuita sin veredicto verificable no cuenta y se lanza su reserva.
Cada lente escribe solo en su carpeta. PROHIBIDO abrir, listar o buscar en la carpeta o el informe de otra lente; si ves
uno, dilo en el tuyo.

## G. Pasada de paquete MiMo en el IM
Una lectura de un fichero-paquete montado por comando, sin modelos (diff base...HEAD mas la matriz de la ficha, por
redireccion a fichero), y una respuesta. El paquete se construye con el mecanismo ya implantado (WOT-2026-088t,
commit b6aa1457): `scripts/flight/gen_paquete_lente.py`, documentado en docs/protocol/sistema_agnostico_celdas_y_lentes.md
seccion 8.7; cuatro secciones deterministas en orden (cambio, ficha, matriz, extractos), cada una de hasta 15000 bytes
UTF-8 inline o referencia a fichero si es mayor. SE LANZA CON loop-round --task-type exploracion Y SIN
--challenge-nonce: asi el control de familias y de P34 no la cuenta (check_loop_execution.py excluye esas filas).
NUNCA con el nonce de la ronda. No se hace si MiMo ya es el verificador. Respuesta vacia: se anota, no bloquea y no se
reintenta. Un hallazgo solo cuenta si se verifica.

## H. Medicion (piloto D6, 20 entregas por celda)
Cada LISTO declara: turnos de quien dirige y del revisor, rondas, pasada de paquete (si/no, hallazgos verificados) y
creditos NaN si se conocen.

| Puesto | TR | IM |
|---|---|---|
| Dirige | - | - |
| Escribe | - | - |
| Revisor de la celda | - | - |
| P34 revision 1 | - | - |
| P34 revision 2 | - | - |
| Pasada de paquete | - | - |
| Solo riesgo | - | - |

Valores vigentes de cada celda: docs/protocol/sistema_agnostico_celdas_y_lentes.md seccion 8.1 (fuente unica; no se
duplican nombres de modelo aqui para evitar divergencia cuando cambie la composicion).

Nota: la tabla de celdas por puesto (bloque I de la fuente de diseno) no se sube aqui: vive unicamente en docs/protocol/sistema_agnostico_celdas_y_lentes.md seccion 8.1, fuente unica vigente de asignaciones de modelo/lente.

## Medicion por componente del arranque (WOT-2026-088u)
Ejecutar `python scripts/flight/measure_startup_context.py` con las fuentes disponibles.
El informe agregado se conserva en `docs/audit/wot-2026-088u-arranque-ligero.md`.
La medicion describe el arranque por componente y no promete ahorro.

## I) Clave de roster `ancestro_directo`
Lector canonico: `scripts/flight/flight_roles.py` (no se redefine la
semantica de `active_roles.ancestro_directo` aqui). `flight_stall_check.py`
y `post_relevo_check.py` son consumidores de la clave, no fuentes
adicionales. No aparece `FUNCION_ancestro.md` como artefacto implementado.
