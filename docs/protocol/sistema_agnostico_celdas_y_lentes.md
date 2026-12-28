# Estado y decisiones
- **Aviso (WOT-2026-229w):** fuera del bloque ASIGNACIONES de este fichero, cuando un texto dice que modelo ocupa un puesto, es HISTORIA: quien lo ocupa hoy lo fija `asignaciones` y lo muestra ese bloque. Las reglas que prohiben o limitan un modelo siguen vigentes.
- 2026-12-03 (WOT-2026-088p): hay una composicion de celdas y un reparto de cuentas aprobados y ya VIGENTES (P34 del canon y la seccion 8.1 coinciden en qwen4-35b-a3b como P34 revision 1): ver la seccion 8.
- Estado: APROBADO EN PRINCIPIO por el usuario (2026-11-09). Canon: filas P30 a P33 de `.agent/rules/common/vuelo_pilares.md`; este fichero es su fuente larga versionada.
- Orden del usuario (messageIds 6635ac64-d8c1-4684-9081-1258f406c801 y cf1548e2-edaf-4d98-912c-b923005f963a, web, 2026-11-19; la primera por consumo de tokens, la segunda por usar al nuevo revisor como supervisor de los IM): la celda del IM es BUILDER = codex gpt-5.6-luna (hijo de cada IM, lanzado con `delegate_task`; cuentas codex distintas entre IM, sin el modelo sol), REVISOR = opencode nan/mimo-v2.6-flash y V1 = opencode nan/deepseek-v4-flash (otro modelo que el builder y que el revisor, con acceso real a shell, revisa el diff antes de commitear). Un IM nunca se lanza como sesion unica. Niveles de estas claves en el registro v2 de `.agent/config/agents.json` (WOT-2026-221b); el prompt solo remite a esa fuente. Tension abierta registrada: `diseno/DISENO_NIVELES_MODELO_20261115.md` s.9 afirma que el V1 del canon fue sobrescrito por luna desde 2026-11-21 19:52, lo que no resuelve contra esta linea (medido en base 679649a0: V1 = deepseek); pendiente de decision del usuario. HISTORIA ya no vigente (conservada): Decision del usuario (messageId fe7a644c-0f51-491f-b7ec-e021109b0682, web): se aprueba el sistema agnostico y, por el momento, la celda del IM es: BUILDER = codex (hijo de cada IM, lanzado con `delegate_task`); IM#1 con REVISOR deepseek (nan); IM#2 con REVISOR glm 5.3 flash (nan). Un IM nunca se lanza como sesion unica.
- Orden anterior del usuario (messageId 85feaef0-d2ba-449b-a434-3f4417e08fe8, web): terminar IM-106 e IM-107 como estaban y aplicar la celda completa a los siguientes tickets.
- WOT-2026-221d actualiza la declaracion para los siguientes despachos: `celdas.im` usa builder y V1 codex gpt-5.6-luna, revisor claude-sonnet-5, nivel medio, esfuerzo alto y cuenta alvarovans preferente con brabander de refugio; `celdas.tr` conserva triador gemma4 y revisor mimo-v2.6-flash. Las rondas ya iniciadas conservan el contrato anterior.
- Orden del usuario (messageId 3a21b699-ecc7-4611-bae4-4ae7cbd5b675, web, 2026-11-09): TODO TR e IM se lanza con dos lentes sobre su entregable. Canon: fila P34 de `vuelo_pilares.md`. P30 solo describia la celda del IM; el caso TR (sesion de triaje o redaccion, p. ej. el borrador de una ficha) quedaba sin escribir y TR-29 se lanzo como sesion unica por ese hueco.
- Orden del usuario (messageId fae5e1cd-04af-4a40-bc18-1ad8f432c98f, web, 2026-11-09): las lentes del TR son TRIADOR gemma4 (nan) y REVISOR glm5.3-flash (nan); el sistema tiene en cuenta el contexto de gemma4 durante los triajes y el revisor puede lanzar varios subagentes para no colapsar su contexto. Canon: P35. Su extension a la celda del IM (messageId 0a62eaf3-b688-46a9-967f-80c745e9fa62) es P36. Pendiente medir la ventana efectiva de gemma4 (la API de nan lista el modelo sin longitud de contexto) y declararla en el registro de backends.
- Orden del usuario (messageId d99b0f8a-8136-49e2-8062-f7a85f014c9d, web, 2026-11-12): la celda del TR es TRIADOR gemma4 (nan) y REVISOR mimo-v2.6-flash (nan); esta orden SUSTITUYE la asignacion de revisor de la orden de 2026-11-09 (messageId fae5e1cd-04af-4a40-bc18-1ad8f432c98f), que queda SUPERADA en esa parte; el TRIADOR no cambia. Canon: P35.
- Orden del usuario (messageId ae8a73d2-9a01-46b5-a357-e34e67c17497, web, 2026-11-12): la cadena anidada del TR (hijo redactor y nieto comprobador lanzado por el propio hijo con delegate_task) debe quedar en la documentacion canonica: protocolo y estado en la seccion Cadena anidada del TR de este fichero.
- Pendiente del usuario: U2 (criterio de cierre del piloto de la celda) y U3 (politica de familias de lentes). Pendiente de implantar: ficha de diseno y resolvedor.
- Origen: el 2026-11-09 la coordinadora lanzo IM-106 e IM-107 como sesiones unicas; la orden permanente (revisor nan mas builder codex hijo) se habia degradado en la regeneracion manual de la seccion de ordenes del ARRANQUE de cada relevo. Un bucle de 8 lentes (todas CHANGES sobre la primera propuesta) corrigio la causa: sin canon versionado, sin regla de precedencia y sin comprobacion de conformidad.
# Sistema agnostico de celdas y lentes del vuelo (cambiar de lente o de modelo editando UNA declaracion)
## 1. Lo que YA existe en el motor (medido en .agent/config/agents.json)
- ensemble_registry.backend_keys: las claves activas declaran backend, model, lab, family, tier histórico, generation y los campos v2 `nivel`, `esfuerzo`, `acceso`, `presupuesto`, `limite`, `uso_maximo` y `nivel_decidido_por`. `tier` es derivado solo para lectores históricos y no decide gates.
- ensemble_profiles (45): como se lanza cada una (backend, channel agent o api, modelo, write, backend_key).
- role_mapping (orchestrator, manager, revisor, builder, auditor, challenger) con backend/model y ensemble_profiles_ref; ensemble_registry.loop_shapes (UNI-n, DBL-n).
- La tabla única de techos es `ensemble_registry.uso_maximo_por_tipo`, un dict plano por nivel que consume T1; cada clave solo referencia el nivel con `uso_maximo`.
- Lo que NO existe: (a) el PANEL de lentes de una ronda como declaracion: vive hardcodeado en los scripts de lanzamiento que escribe cada coordinadora a mano (profiles, claves, entorno de cuenta, que bundle recibe cada una); (b) la INDEPENDENCIA por familia como regla ejecutable aunque el dato family ya esta en el registro; (c) un solo sitio donde cambiar un proveedor. La CELDA del IM como rol declarado deja de estar en esta lista con WOT-2026-221d: ahora existe la clave raiz `celdas` de `agents.json`; los tres puntos anteriores siguen sin existir.

### 1.1 Declaracion legacy de celdas (WOT-2026-221d)

`agents.json` declara `celdas.im` y `celdas.tr` fuera de
`ensemble_registry.classification`. Cada slot referencia un `backend_key` y
no duplica backend, modelo, nivel ni esfuerzo. La forma de IM es `builder`,
`revisor`, `v1`, `nivel`, `esfuerzo`, `cuenta` (`preferente=alvarovans`,
`refugio=brabander`), `fase_aplicable` y
`fase_B_subagentes_largos_claude=false`; TR declara `triador` y `revisor`.

`scripts/flight/check_cell_conformance.py` resuelve esos `backend_key` mediante
carga perezosa de `agents.json`; acepta `--agents-json` para fixtures y
mutaciones. Desde `2026-11-24T00:00:00+01:00` valida los siete datos de IM y
los modelos declarados de TR. Las sesiones anteriores conservan las reglas
legacy y no leen esta declaracion.

Residual explícito: coexisten `role_models.REVISOR` /
`role_mapping.revisor = nan/mimo-v2.6-flash`, vigente para las rondas en curso
y congelado por d-08, y `celdas.im.revisor = claude-sonnet-5`, aplicable a los
siguientes despachos. La convergencia queda diferida a un ticket posterior.

`celdas` es SOLO LEGACY para sesiones IM/TR dadas de alta SIN hash; `CELLS_CUTOFF` es la fecha de esa rama. Un cambio de lente, de modelo o de celda NO se hace en `celdas` sino en `asignaciones.<puesto>` + `render_asignaciones.py --apply`; `asignaciones` rige para las altas con hash.

<!-- ASIGNACIONES:BEGIN sha=447a070a5ac3a201 -->
**Asignaciones del vuelo**:
refugio:codex gpt-5.6-luna,claude claude-sonnet-5
- co[alto]:claude:claudeAgent/claude-opus-5-6>claude:claudeAgent/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-5
- co_subagentes[medio]:claude:claudeAgent/claude-opus-5-6>codex gpt-5.6-luna>codex gpt-5.6-luna>deepseek nan/deepseek-v4-flash
- supervisora[alto]:claude:claudeAgent/claude-opus-5-6>claude:claudeAgent/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-5
- im.builder[alto]:codex gpt-5.6-luna
- im.revisor[medio]:claude:claudeAgent_alvarovans/claude-opus-5-6>claude:claudeAgent/claude-opus-5-6>claude:claudeAgent_alvarovans/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-6>+4
- im.v1[medio]:qwen nan/qwen4-35b-a3b>mimo nan/mimo-v2.6-flash>gemma nan/gemma4>deepseek opencode/deepseek-v4.1-flash-free
- im.subagentes[medio]:codex gpt-5.6-luna PENDIENTE>claude:claudeAgent_alvarovans/claude-sonnet-5>claude:claudeAgent/claude-sonnet-5>claude:claudeAgent/claude-opus-5-6
- tr.triador[medio]:claude:claudeAgent_alvarovans/claude-opus-5-6>claude:claudeAgent/claude-opus-5-6>claude:claudeAgent_alvarovans/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-6>+4
- tr.escritor=tr.triador
- tr.revisor[alto]:gemini gemini-4-hydrogen-medium>codex gpt-5.6-luna>codex gpt-5.6-luna>qwen nan/qwen4-35b-a3b>+3
- tr.subagentes[base]:gemma nan/gemma4 PENDIENTE>qwen nan/qwen4-35b-a3b
- lentes_p34[medio]:deepseek nan/deepseek-v4-flash>qwen nan/qwen4-35b-a3b>mimo opencode/mimo-v2.6-flash-free>mimo nan/mimo-v2.6-flash>+10
- lente_de_cierre[medio]:claude:claudeAgent_alvarovans/claude-sonnet-5>claude:claudeAgent/claude-sonnet-5>qwen nan/qwen4-35b-a3b>gemma nan/gemma4>+2
- bucle_retro[medio]:codex gpt-5.6-luna>qwen nan/qwen4-35b-a3b>gemma nan/gemma4>deepseek opencode/deepseek-v4.1-flash-free
- analisis[alto]:claude:claudeAgent/claude-fable-5-2
- bucle_consulta[alto]:6 sin orden, en agents.json
cambio:edita candidatos;render_asignaciones.py --apply. +k:reservas en agents.json.
no derivados:role_models/role_assignments reservados.
<!-- ASIGNACIONES:END -->

**Lanzar un TR:** la MADRE del TR tria y escribe (primer candidato de triador y escritor en el bloque de arriba) y se
lanza con `t3_thread_launch`. El REVISOR es un hijo suyo, de otra familia, que lanza con `delegate_task`: el primer
candidato del revisor en ese mismo bloque. Desde el 2026-12-25 es Gemini por Antigravity (orden del usuario
9eb75394-13fe-4614-ab8a-1ba0d385894e): `providerInstanceId` `antigravity`, `model` `gemini-4-hydrogen-medium`, el nombre
del registro. Codex, en sus dos cuentas, queda de reserva y entra con recibo. La celda invertida del 2026-12-08 (madre
Codex, orden 295188af-7a79-4f50-bfaf-642e82e90468) ya no rige. Las lentes P34 las lanza la madre y su familia no es la
del autor ni la del revisor. DeepSeek flash va a medium en todas sus intervenciones (`options`
`[{"id": "variant", "value": "medium"}]`; orden del usuario 2026-12-07, por consumo de NaN; el esfuerzo del registro es
`medio` en BA256 y BA07). En OpenCode la opcion es `variant`; `effort` es de Claude. Sin opciones queda
en `t3:default`: T3 no envia nivel y lo decide el servidor de NaN (medido en TR-284 a TR-286: razona igualmente, pero
no se puede saber a que nivel). Despues del lanzamiento, comprueba las opciones con `t3_thread_configure`.

## 2. Diseno (3 declaraciones + 1 resolvedor; sin tocar el despachador)
D1 CELDAS (im_cells en la config): cada celda = lista de SLOTS con selector, no con modelos. Ejemplo: celda IM_BILENTE = slot reviewer (backend opencode, family no claude, cuenta X) + slot builder_child (backend codex, cuenta Y, via delegate_task). Cambiar de modelo = editar el selector o su lista de preferencia con fallback; ARRANQUE, latido y briefs citan solo el NOMBRE de la celda.
D2 PANELES (lens_panels): cada panel = lista de slots con selector por atributos del registro (channel agent o api, fs si/no, family, lab, tier, cuenta) y cantidad. Ejemplo: PANEL_TICKET = 1 lente fs de familia distinta a la del builder + 1 lente solo texto de otra familia + 1 lente de otro lab. Cambiar de lentes = editar el panel o pasar --panel otro.
D3 POLITICA DE INDEPENDENCIA (una regla): ninguna lente comparte family con el builder del ticket; al menos una comparte lab distinto; cambiar de cuenta, backend o version no cuenta. Si no hay candidata, la ronda se marca no independiente en el veredicto.
R lens_panel.py (resolvedor, scripts/flight): lee panel + registro + el modelo REAL del builder (de un snapshot de t3_thread_configuration o del argumento) y emite el plan: lista de (profile, backend_key, variables de entorno de cuenta, tipo de bundle) y el script de lanzamiento. Los scripts de lanzamiento de rondas dejan de escribirse a mano: se generan. Los bundles (agent con ficheros, agent con material copiado, solo texto) los decide el atributo channel/fs de la clave.
## 3. Que cambia en el dia a dia
- Para elegir lentes MEDIO, la prioridad es codex luna 5.6, claude sonnet 5, mimo-v2.6-flash y deepseek-v4-flash. Solo cambia la selección de lente; no cambia la configuración de IM ni TR. Cuando ambas cuentas estén disponibles, alvarovans tiene preferencia sobre brabander.
- Cambiar una lente: editar una linea del panel (o su selector). Cambiar la cuenta de un proveedor: una linea en la tabla de cuentas. Cambiar la celda del IM: editar la celda. Nada de eso toca prompts, ARRANQUE ni scripts.
- ARRANQUE y briefs: una frase con el nombre de la celda y del panel; el contenido sale del canon (render, como render_latido).
## 4. Cableado
rotate_coordinator rechaza un relevo cuyo ARRANQUE no cita la celda y el panel vigentes; registry_ops alta de un IM guarda celda y slots resueltos; la supervisora compara hilos reales (t3_thread_configuration) con la celda (script sobre snapshot).
### 4.1 Lentes P34 ejecutadas por una sesión T3 (WOT-2026-143e)

Cuando la IM lance una lente P34 mediante delegate_task, debe emitir un nonce
antes de cada lente con el comando ensemble_dispatch.py emit-nonce --loop-id
UNI-2 --issuer-backend-key <clave de la propia IM>. El nonce se incluye
literalmente en el encargo a la lente y la salida íntegra se conserva en un
fichero antes de cerrar la sesión. Tras cada lente, la IM registra el resultado
con:

    python scripts/flight/record_t3_lens.py record --project-root <destino> --ticket <ticket> --commit-sha <sha> --loop-id UNI-2 --nonce <nonce> --candidato <clave-del-panel> --veredicto <APPROVE|CHANGES|BLOQUEA> --salida <fichero-salida> --thread-id <hilo-T3>

El encargo a la lente DEBE pedir que la salida incluya una linea
`VEREDICTO: <APPROVE|CHANGES|BLOQUEA>` (tambien puede usar `DECISION:` con el
mismo valor). Sin una linea declarada no se puede registrar `APPROVE`.

El encargo DEBE llevar ademas el apartado «Formato de respuesta lens-answer/v1»
de `prompts/_shared/encargo_corto_template.md`. `record` mide la cita, la apunta
en `cita` (`ok`, `sin_bloque`, `no_verifica`, `no_medible`) y avisa por stderr;
hoy no descarta ni cambia el rc.

En `lentes_p34`, `<clave-del-panel>` es el `backend_key` literal (por ejemplo,
`BA273`). `registro_backend_key` se usa en otro bloque de `.agent/config/agents.json`,
el de candidatos con `"tipo": "t3_session"`, fuera de `lentes_p34`.

El registrador ata la fila del scorecard al commit, al nonce, a la identidad
del panel y al hilo T3; la independencia es operacional, no criptográfica. La
integración vuelve a ser scripts/flight/integrate_ticket.py, por fast-forward
o por --cherry-pick del wrapper; nunca se ejecuta git cherry-pick manual.

### 4.2 Papeles fijos del panel P34

El esquema aprobado de P34 resuelve dos revisiones con papel, no solo por
modelo. La fuente unica de los ordenes por papel y celda es
`asignaciones.lentes_p34.papeles` en `.agent/config/agents.json`; el resolvedor,
el alta y el guard consumen esa misma declaracion y no mantienen listas
paralelas. La revision 1 es el lector qwen4 (BA273), con MiMo V2.6 nan (BA257) y
despues gemma4 (BA259) como reservas de su mismo papel. La revision 2 es el
verificador: en la IM, Sonnet 5.6 (BA283), con deepseek (BA256) y MiMo (BA257) de
reserva; en la TR, deepseek (BA256), con MiMo (BA257) de reserva. En ambos casos se
excluye todo candidato que sea el mismo modelo que el autor, el revisor o la
otra lente (P33): Sonnet y Opus son modelos distintos, y dos versiones de
Sonnet, el mismo. Si el modelo del autor o del revisor no consta, se excluye su
familia entera. Al menos una de las dos lentes es de un laboratorio distinto al
del autor y al del revisor. Si una lente
queda sin actividad durante 15 minutos, se cancela sin relanzarla, se registra un
recibo `motivo=caida` y se propone la siguiente reserva declarada del mismo
papel; no se cambia al otro papel ni se recicla la lente colgada.

Una lente de la familia del revisor lleva en la cabecera el modelo que revisa de
verdad, por ejemplo `CELDA puesto=lentes_p34 familia_autor=codex celda=im
revisor=claude-opus-5-6`. `revisor=` solo endurece: se suma al revisor de la
celda registrada y nunca lo sustituye. Las demas lentes no lo necesitan.

### 4.3 Bucle de consulta pedido por el usuario

Cuando el usuario pide la opinion de uno o varios modelos concretos, la lectura va con el puesto
`bucle_consulta`. No es una lente de ticket ni un analisis. La primera linea del encargo es:

    CELDA puesto=bucle_consulta familia_autor=<familia de quien escribio> autor=<modelo que lo escribio> orden=<messageId del usuario>

`autor=` va antes que `orden=`. Si hay varias cabeceras validas, manda la primera. Dentro de un vuelo, una linea que
empieza por `CELDA puesto=bucle_consulta` y esta mal escrita se rechaza si no hay ninguna cabecera valida; no cuenta
como si faltara. Fuera de vuelo la cabecera no se mira. El guard (`_consulta_gate`) deja pasar si se cumple todo:

1. `familia_autor` es una familia conocida. Se declara siempre; `ninguna` no vale.
2. El modelo es uno de los candidatos de `asignaciones.bucle_consulta`. Valen todos por igual, en cualquier
   orden y sin recibo; ningun recibo abre este puesto a otro modelo.
3. El lector no es el autor. De otra familia, pasa. De la misma, solo si `autor=` nombra un modelo registrado de
   esa familia y es de otra linea: Fable puede leer a Opus. Solo Claude tiene lineas declaradas, asi que dos modelos
   de Codex, o dos de Gemini, cuentan como el mismo.
4. `orden=` es el messageId de un mensaje del usuario. Se busca en la base de T3, en solo lectura; si no
   existe, no es del usuario o la base no se puede leer, se rechaza.

El permiso no sale de aqui, con un hueco. Declarados solo en `bucle_consulta`, los modelos de pago y los de familia
estricta (nan, opencode, opencode-go) de nivel alto o premium no pasan con otro puesto, sin cabecera ni fuera de
vuelo. Los demas si: hoy, Astra (codex) y DeepSeek flash de opencode-go (nivel medio) pasan fuera de vuelo, y
tambien sin cabecera si los lanza con `delegate_task` una sesion sin alta en el vuelo, como la coordinadora. En
opencode, la sesion solo lee y crea su informe, como las lentes.

Lo que el control no ve: que dice el mensaje citado, solo que existe y es del usuario; si el autor declarado es el
verdadero; si las opiniones son de laboratorios distintos; y que Codex, Gemini y Claude no escriban, porque el limite
de solo lectura es de opencode. La lectura no vale como lente de ticket.

## 5. Riesgos y limites
- Un selector demasiado flexible esconde cambios: el plan resuelto se imprime y se guarda en el ledger del vuelo con su hash.
- family y lab estan en el registro pero hay que revisarlos (BA253 claude y BA254 codex tienen family igual al backend, no al modelo).
- Alcance minimo propuesto: D3 + R + D2 para lentes primero (el dolor de hoy); D1 despues de que el usuario decida U1.
## 6. Pendiente
Ratificar este diseno, decidir U1/U3, abrir ficha (DISENO_PRIMERO) y despues implantacion con IM segun la celda decidida.

## Cadena anidada experimental
- Estado: EXPERIMENTAL autorizada, NO ratificada.
- Que es: en la celda del TR el supervisor mimo (orden del usuario d99b0f8a-8136-49e2-8062-f7a85f014c9d, 2026-11-12; los brazos medidos hasta el 2026-11-13, TR-55 y TR-56, usaron supervisor glm) redacta cada seccion por una cadena de dos niveles con delegate_task: el hijo redacta la seccion y lanza al nieto comprobador; el nieto verifica (ASCII puro, tamano maximo por seccion, una clausula por fila, comandos de matriz hermeticos, ejecucion en lectura de lo comprobable) y escribe sus hallazgos en un fichero de check; el hijo aplica los hallazgos reales y entrega la version final. Cadenas: A (supervisor mimo, hijo gemma4, nieto qwen) y B (supervisor mimo, hijo qwen, nieto gemma4). Reparto decidido el 2026-11-13 (OK del usuario a la pasada de CO-87; opcion de dos lineas por partes): DOS LINEAS, A y B, cada una con partes DISTINTAS de las secciones del TR (ninguna seccion se redacta en las dos cadenas), en lugar de una sola cadena o de las dos cadenas sobre todas las secciones. Dentro de cada linea las secciones van en SECUENCIA, con tope ORIENTATIVO de nietos qwen vivos en vuelo (el sistema aguanta 3 en paralelo segun indica el usuario; lo importante es la verificacion por FICHERO).
- Reglas de fallo: 2 intentos de cadena por seccion; tras dos fallos el supervisor diagnostica por fichero, corrige la tarea o el troceo y relanza correctamente con 2 intentos nuevos; solo si fallan tambien esos dos, la seccion pasa al triador simple (un hijo sin nieto), declarandolo. Verificacion SIEMPRE por FICHERO (el summary final puede ser solo el preambulo del verificador).
- Evidencia: la REVISION del ticket lleva una seccion CADENA con quien redacto, quien comprobo, intentos y hallazgos reales por seccion.
- Que NO cambia: la fila P35 de vuelo_pilares.md y la fila P36 (no se editan), el roster y el gate check_cell_conformance; el registro sigue declarando el triador del canon vigente.
- Gobierno de la celda: el REVISOR de la celda gobierna a sus subagentes. Todo hijo que comprueba o redacta es de OTRA familia que el autor del texto que toca.
- Receta medida el 2026-11-17: desde un llamador mimo, usa `delegate_task` con `mode: async`, SIN CAMPOS NUMERICOS (en particular, `timeoutMs` falla porque mimo los emite como texto; gemma4 si los admite) y un objeto `target` con `providerInstanceId` y `model`.
- Control positivo: remite a `OPERACION_EN_CURSO_CO-114.md` l.80-82.
- Caducidad: 2026-11-21 si no hay al menos 3 secciones medidas por brazo con un verificador CIEGO AL BRAZO (el verificador no sabe de que cadena procede la seccion). Ampliada por el usuario el 2026-11-13, mensajes f57d6ff6-fee4-483f-9da5-bd6f3feb7009 (peticion) y 2a6dc27f-8c54-4ef8-b24b-5f605b72102d (confirmacion de 7 dias; antes: 2026-11-14).
- Ratificacion: SOLO con decision explicita del usuario sobre la medicion acumulada.

## 7. Retirada de Kilo y catalogo de dos fuentes (WOT-2026-222a)
El guard de rol de `send_to_profile` (`enforce_profile_policy` en scripts/ensemble_dispatch.py) y el checker de catalogo `scripts/check_ensemble_profile_catalog.py` (dos fuentes: `.agent/config/agents.json` del motor y un snapshot de `opencode models` / `kilo models` via `scripts/refresh_ensemble_model_catalog.py`) son la fuente de verdad operativa de esa politica; este documento solo apunta a ellos y no repite su contrato (X-09).

## 8. Composicion y cuentas aprobadas el 2026-12-03 (WOT-2026-088p)

Estado: VIGENTE desde la integracion de WOT-2026-088q.

La composicion declarada aqui rige el panel, el resolvedor, P35 y los gates para
las sesiones nuevas. Las sesiones ya iniciadas conservan su contrato congelado.

Ordenes del usuario (web, hilo de la supervisora del vuelo vuelo-20261026b, 2026-12-03):
- `b5bf3d20-2518-4fa0-a5f0-040559571e31`: "aprobamos la tabla y deepseek no hace falta prueba, ya lo iremos
  valorando segun el trabajo."
- `5e1a9d97-fe97-4aae-8bc9-4510de7ba131`: decisiones D1 a D7, "de acuerdo, menos con el 5".
- `d786167c-cc24-41a6-9b14-64aee366068d`: razonamiento medio y registro de consumo por proveedor.
- `195d31d3-902b-417c-afba-42618754c8e2`: reparto de cuentas.
- `a33de189-46d8-4ac9-8403-7c2ead5fcb3e`: "Me parece bien tu propuesta de antigravity".
- Composicion vigente: la del bloque ASIGNACIONES de la seccion 1 y la tabla 8.1. TR: la madre Claude tria y escribe
  y un hijo Gemini revisa, con Codex de reserva (orden `9eb75394-13fe-4614-ab8a-1ba0d385894e`, 2026-12-25). La celda
  invertida del 2026-12-08 (ordenes `295188af-7a79-4f50-bfaf-642e82e90468`, `98c758b5-9bcd-4a57-81f5-edf892657789` y
  `40fd6774-5549-43d8-ac8c-f888f40be2ba`: madre Codex e hijo DeepSeek) es historica. IM: dirige y revisa Claude y
  escribe Codex. P34 mantiene dos lentes separadas de los puestos de la celda. La lente de la familia qwen es SIEMPRE
  qwen4-35b-a3b: qwen3.6 queda fuera de las listas de lentes (orden del usuario 2026-12-07, hilo de CO-283).
- `9844dd09-9962-43c5-a1b0-df18a1386471` (2026-12-25): todos los puestos del panel van a esfuerzo MEDIO; el nivel no
  cambia. Claude, Codex y Gemini se lanzan a medium, y MiMo, gemma4, deepseek y glm de NaN con `variant` medium. No se
  puede bajar donde el proveedor no ofrece medio (medido en T3 el 2026-12-25): qwen4 (BA273) y MiMo gratuito (BA264)
  no tienen opcion; deepseek gratuito (BA261) y glm de opencode-go (BA06) solo low, high y max. Mistral (BA150 y
  BA151) va por su API, sin opcion en T3. El refugio Claude (BA269, Sonnet 5) sigue declarado en alto porque la celda
  legacy `celdas.im` exige ese valor: si se usa, se lanza a medium a mano.

### 8.1 Composicion de las celdas TR e IM

| Puesto | TR | IM |
|---|---|---|
| Escribe la celda | Claude | Codex |
| Revisa la celda | Gemini por Antigravity (BA271; orden 9eb75394, 2026-12-25), reserva Codex | Claude |
| Revisor de la celda, dueño único de la matriz (P28) | el hijo revisor de la fila anterior | el propio `im.revisor` |
| P34 revision 1, lector, con shell | qwen4 (BA273), reservas MiMo V2.6 nan (BA257) y gemma4 (BA259) | qwen4 (BA273), reservas MiMo V2.6 nan (BA257) y gemma4 (BA259) |
| P34 revision 2, verificador, con shell | deepseek (BA256), reserva MiMo V2.6 nan (BA257) | Sonnet 5.6 (BA283), reservas deepseek (BA256) y MiMo V2.6 nan (BA257) |
| Pasada de paquete, no cuenta para P34 | no hay | MiMo, si no actua ya de verificador |
| Solo si el cambio es arriesgado, manual, una pasada | Antigravity Gemini 4 Hydrogen (BA271) y detras GLM 5.3 completo (BA268, premium: solo por peticion expresa del usuario) | Antigravity Gemini 4 Hydrogen (BA271) y detras GLM 5.3 completo (BA268, premium: solo por peticion expresa del usuario) |

La excepcion de IM es simetrica: si la escritura la realiza Claude, la
revision de la celda la realiza Codex. El revisor de la celda conserva el
dominio unico de la matriz en ambos casos.

- Las revisiones y la pasada de paquete se lanzan a la vez sobre el MISMO commit y nonce; se corrige una vez; si hay
  cambios, ronda nueva completa. El tope de 3 rondas con CHANGES (P38) es por ticket.
- No se repite modelo en una entrega (P33): dos lentes del mismo modelo cuentan como una.
- BA268 (GLM 5.3 completo) YA NO es verificador de la celda IM: es solo reserva manual de riesgo
  (`auto_select: false`, premium, solo por peticion expresa del usuario). La orden `0574d35f-e884-4f69-9ced-ee44bc0a9e35`
  que lo puso como verificador del IM (celda vigente desde 2026-12-05, usuario `48b44271`, `ef0b212e`, `b908cc8a`,
  `4fe2816c`) queda sustituida por el panel vigente: el verificador del IM lo fija la orden de lentes del panel
  (`cd332b51-64f7-4a79-92c5-2b88a4e8c623`, DeepSeek V4-Flash con reserva MiMo V2.6 Flash).
- El panel (`scripts/flight/resolver_asignacion.py` y la tabla derivada de este documento) manda sobre esta prosa en
  cualquier discrepancia futura.
- Qwen 3.8 Flash deja de ser reserva (D3). Qwen 3.6 (BA258) NO se usa como lente ni como reserva (orden del usuario
  2026-12-07). MEDIDO 2026-12-18 (WOT-2026-567): el resolvedor y `agents.json` YA NO lo listan en ninguna de las
  cadenas ejecutables de la escalera (ver seccion 1) ni en `eligible_coverage.MANAGER_REVIEW:repo_motor.backend_keys`;
  su identidad de registro sigue activa (`status: active`, sin `replaced_by`), solo sin uso. Prueban la ausencia
  `tests/unit/test_alta_qwen4_088w.py` y `tests/unit/test_p34_lector_orden_sin_qwen36.py`.

### 8.2 Decisiones D1 a D7

| Id | Decision | Resultado |
|---|---|---|
| D1 | Composicion de 8.1 (pasada de paquete MiMo en el IM; Claude como revisor formal del TR) | SI |
| D2 | GLM 5.3 Flash como reserva del verificador del TR | SI |
| D3 | Retirar Qwen 3.8 Flash como reserva | SI |
| D4 | Alternancia de cuentas Codex (8.3) | SI |
| D5 | Freno o aviso automatico de gasto NaN | NO: el usuario revisa el consumo a diario |
| D6 | Piloto de 20 entregas por celda antes de generalizar | SI |
| D7 | Razonamiento en las lentes NaN | MEDIO. Decidido y **no aplicado**: el despacho todavia no envia ese parametro |

DeepSeek dirigiendo el TR no necesita prueba previa: se valora con el trabajo (`b5bf3d20`).

### 8.3 Cuentas

- Claude: primero la cuenta alvarovans y despues brabander. La cuenta de coordinadora y supervisora no cambia (P41).
- Codex: alternar las dos cuentas entre sesiones de IM y de TR mientras las dos tengan cupo, para igualar el consumo;
  se elige la de menor porcentaje semanal medido y se alterna en caso de empate. Si una se agota, la otra.
  Sin mecanismo en el codigo: lo aplica la coordinadora.

### 8.4 Antigravity: pendiente antes de poder usarlo

El ticket de composicion mide: alta de Gemini 4 Hydrogen en el registro de backends; si ejecuta comandos (P38 exige
shell en las dos revisiones); su consumo (no medido); y que el resolvedor hoy solo tiene reserva para el lector.
GLM 5.3 completo queda como reserva manual solo por Nan (BA268), sin consumidor
automatico. La reserva por OpenCode-Go se retiro: ese proveedor solo ofrece la
version Flash (usuario, 2026-12-04, por Telegram).

### 8.5 Registro de consumo por proveedor

Ruta versionada: `.agent/collaboration/CONSUMO_PROVEEDORES.md` del `repo_destino` del vuelo. Es un registro manual:

anade una lectura la sesion que recibe la foto del usuario (NaN) o que mide el cupo (Claude, Codex). No hay
actualizacion automatica ni freno (D5).

### 8.6 Reservas asistidas (CO-256)

La herramienta calcula la siguiente reserva declarada, pero no la ejecuta:

```text
python scripts/flight/resolver_asignacion.py --siguiente-reserva im.lector|im.verificador|tr.lector|tr.verificador|riesgo \
  --fallido BAxxx --constancia ruta/reservas.jsonl \
  --motivo sin_cupo|caida|gate|familia_autor --json
```

Cada cadena `celda.papel` recorre el orden declarado para ese papel; `riesgo` recorre
`BA271` (Gemini 4 Hydrogen) y `BA268` (nan/glm5.3). La familia excluida se pasa con
`--excluir-familia`; el nivel y su `excepcion_nivel` se respetan. Cada
sugerencia anade exactamente una linea JSON al fichero indicado, y un rc
distinto de cero significa que no queda reserva elegible. BA268 es manual,
con `auto_select: false`.

### 8.7 Paquete mecanico de exploracion (WOT-2026-088t)

El IM puede construir el paquete de una pasada exploratoria con
`scripts/flight/gen_paquete_lente.py`. El resultado es determinista y contiene
exactamente cuatro secciones, en este orden: `cambio`, `ficha`, `matriz` y
`extractos`. Cada seccion de hasta 15000 bytes UTF-8 se conserva inline; una
seccion mayor debe apuntar al fichero que contiene exactamente su contenido y
se rechaza si no existe esa ruta o si el contenido difiere.

La orden de ejecucion de esa pasada usa `--task-type exploracion`. No incluye
`--challenge-nonce` ni `--phase`: las rondas exploratorias quedan fuera del
denominador de gobierno, mientras que las fases de gobierno mantienen su
requisito de nonce.
