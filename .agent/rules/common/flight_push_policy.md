#### Push por vuelo: UN solo push al final de TODOS los tickets (2026-10-19)

- DECISION DE PROCESO: la publicacion se difiere al final del vuelo, nunca por ticket (2026-10-19).
  BUSQUEDA-PREVIA: PROTOCOLO ENCONTRADO: `prompts/orchestrator_session_bootstrap.md`, seccion "Modo ORQUESTADOR de pipeline multi-ticket (paso 0)", frase "UN solo push al final de TODOS los tickets de la cola/vuelo, con OK humano explicito"; `prompts/orchestrator_pipeline_codeonly.md:203` ("Push AGRUPADO al final de TODOS los tickets del vuelo ... NO push por ticket") y la seccion 7 de `prompts/manager_orchestrator_loop_backlog.md` (informe antes del push). Esta seccion EXTIENDE esa regla a todo vuelo multi-ticket; no la inventa.

**La publicacion es una accion del VUELO, no del ticket.** Durante un vuelo (batch
autonomo, pipeline code-only o cadena de cierres), cada ticket se cierra EN LOCAL con su
commit y **NO se pushea entre tickets**. El push se ejecuta UNA sola vez, al final del
vuelo: despues del ULTIMO ticket, con la suite canonica verde sobre el HEAD final y los
gates de publicacion de la seccion siguiente (Gate 1/Gate 2) satisfechos.

Motivo: cada push intermedio exige una autorizacion humana y rompe la autonomia del vuelo.
La autorizacion inicial de publicacion se registra en la PREPARACION del vuelo como
INTENCION -- una sola decision, por adelantado, no goteando ticket a ticket (misma
logica que `batch-agrupar-preguntas-antes-de-arrancar`). El push final exige ademas la
CONFIRMACION DEL ARTEFACTO mediante la frase canonica definida y verificada por
`scripts/flight/verify_user_authorization.py`. La frase se emite y consume sobre el
HEAD que se va a empujar; cada integracion del Gate 2 o rechazo non-fast-forward
exige una frase nueva. El verificador lo impone: `collect_push_context` exige
`tested_commit_sha == HEAD` en `scripts/flight/verify_user_authorization.py:1257-1284`,
y `_range_commit_count` rechaza `not-ancestor` en `:1216-1245`.

  En PS6c, un rojo canónico de un SHA anterior, distinto y ancestro verificable
  del SHA actual, se informa con su SHA y número de rojos pero no bloquea S.
  Tampoco lo bloquea un rojo del mismo SHA si salió de la suite en paralelo en el
  mismo clon que se va a sellar, sin cambios desde entonces y sin un rojo en serie
  de ese SHA: se informa igual y se sella en serie. Cualquier otro rojo del mismo
  SHA o cualquier evidencia ilegible sigue bloqueando fail-closed.
  (CAMBIO 2026-12-23; id b053b5dd-f0cb-457c-a558-f85e1fdba2d1)
  Un árbol registrado sin suite canónica en su sello, o sin parte de la evidencia que
  hace falta (retirado, sin corridas, a medias, con una focal posterior), no es
  evidencia ilegible: se salta y se cuenta a la vista. Sí es un rojo del mismo SHA, esté
  donde esté, el que dio la última suite canónica de ese SHA según su sello o su
  historial; y sí es evidencia ilegible el fichero que hace falta para saberlo, si
  existe y no se puede leer.

- **Sin autorizacion registrada no hay push.** Un vuelo que termina sin decision de
  publicacion queda en estado declarado `PUBLICACION_PENDIENTE_AUTORIZACION`: todo
  commiteado y verde en local, remoto intacto. La autorizacion NUNCA se infiere del
  silencio ni se pide a mitad de vuelo.
- **El push final es unico y agrupado.** Si la rama remota avanzo, aplica el Gate 2 de la
  seccion siguiente; no se reabre el Gate 1 (el `tested_commit_sha == HEAD` del commit
  final ya verificado sigue siendo el ancla).
- **Alcance:** todo vuelo con uno o mas tickets. Un ticket suelto que NO forma parte de un
  vuelo puede pushearse al cerrarlo; si forma parte de un vuelo, espera al final del vuelo.

#### Excepcion: rama de prueba de CI sin frase (permiso permanente, 2026-12-05)

Permiso del usuario, vigente hasta que lo revoque (messageId
`61fc5897-7b54-40f7-bbbd-c6ed2899339c`): publicar la rama de prueba de CI del motor y abrir
su PR sin frase. Condiciones, todas:

- Solo la rama `ci/prueba-vuelo-20261026b` del motor: nunca `main` ni el destino.
- Solo con la suite completa verde sobre ese mismo commit y gitleaks verde
  (`verify_user_authorization.py --check-gates`). La barrera de pre-push de
  `check_push_authority.py` queda cableada para `refs/heads/ci/prueba-*` del
  motor: exige el sello `fresh_green` del SHA local y gitleaks sobre su ventana
  de commits antes de dejar pasar el push crudo.
- Sin `--no-verify` ni push forzado.
- La PR se titula siempre con `[prueba CI, no fusionar]`.
- Si algo no sale verde no se publica y se avisa al usuario por Telegram.

El push a `main` y al destino SIGUE exigiendo frase. Horario de referencia (messageId
`623b792e-e2f9-4ced-a14e-425dc4c14a36`): congelar a las 04:00 locales, rama de prueba hacia
las 06:00 y frases de `main` y destino a las 09:30. La premisa viva es `push_rama_prueba` en
`PREMISAS_VUELO.json` del vuelo. La vía B queda cableada en el hook cliente; sus límites son
`--no-verify`, la ausencia del hook nativo en un checkout y que el refspec explícito con
`--force-with-lease` continúa siendo exclusivo del wrapper con frase.

#### Memoria del cierre de pipeline: se presenta con el push (WOT-2026-239q)

La seccion de memoria del cierre de pipeline (la parte de anadir a la memoria; lo que se
presenta es lo que ya exige `prompts/memory_upload.md`, procedimiento de promocion, paso 1)
la APRUEBA el usuario. Se le presenta en el MISMO momento en que se le presenta el push, que es el momento en que se interactua con el usuario. Si la aprueba, primero se hace el push y despues, al INICIO del pipeline siguiente, se incorporan la memoria y las demas optimizaciones de proceso. (CAMBIO 2026-11-28; id 90b32f19-5a31-4673-99ec-a983d9d2905d)

Cada cierre lleva su hoja de memoria (WOT-2026-582e) en `<destino>/.agent/runtime/pipeline_close/<pipeline>/HOJA_MEMORIA.md`. Contiene `pipeline: <id>` y `lecciones: <n>` con texto debajo, o `sin lecciones: <motivo>`. Sin una hoja valida de ESE cierre no se imprimen las frases de PP, P ni `--print-phrase --cierre`. `--print-phrase` exige `--cierre <state.json>` o `--sin-cierre "<motivo>"`. Que el usuario no apruebe la memoria sigue sin parar el push.


#### Procedimiento minimo de cierre manual y recibo PP (WOT-2026-239z)

La seccion agrega unicamente este procedimiento descriptivo; no convierte el cierre
manual en GREEN, no edita `state.json` para simular una fase y no duplica las reglas
de push, autorizacion ni memoria de las secciones de arriba. Invariante: si K o L2 no
son verificables, el cierre queda DECLARADO/BLOQUEADO, con evidencia, motivo y
messageId del usuario; nunca se presenta como cierre automatico GREEN.

Cuando el remoto avanzo (push no-fast-forward), el Gate 2 ya fijado arriba (seccion
"Extension: push a una rama con trafico concurrente") sigue aplicando sin excepcion ni
duplicado aqui; toda frase consumida sobre un HEAD que cambio exige una frase nueva
sobre el HEAD vigente, igual que fija la regla de arriba.

El procedimiento manual vigente contiene estos pasos, en este orden:

1. Medir y anunciar los HEAD y el estado de M y D antes de comenzar; si el estado no
   cumple las precondiciones del cierre, detenerse y dejar la evidencia.
2. Antes de la suite completa, ejecutar `close_pipeline --cierre-vuelo run` (la opcion va
   delante del subcomando), que comprueba K, L1 y PS, y conservar su rc y salida. Se lanza
   sin ningun pytest vivo, porque PS lo rechaza (`pytest.lock`, `foreign-pytest`). Sin sello
   de la suite para ese HEAD, S no puede pasar: acabar con rc 1 en `PS_PENDIENTE` es lo
   esperado si en `state.json` L1 y PS estan verdes y K esta verde, o declarada
   antes de este `run` como dice el paso 5. Si no lo estan, se corrige antes de lanzar la
   suite. Si K o L2 no son verificables, nombrar esa condicion explicitamente; no escribir
   un veredicto verde ni mutar el estado para ocultar la condicion declarada.
3. Despues, lanzar la suite completa (`--level all`) y, cuando acabe verde, ejecutar
   `close_pipeline --cierre-vuelo resume`, que conserva PS, lee el sello en S y escribe el
   recibo en PP. Se detiene en P porque aun no se ha publicado; el `resume` de despues de
   publicar es otro, el del paso 6. El orden lo exige el recibo: PS tiene que acabar antes
   de que empiece la suite. Si el HEAD del motor o del destino, o uno de sus remotos, avanza
   entre `run` y este `resume`, el cierre repite PS despues de la suite y el recibo del repo
   afectado no cuadra; si avanza el HEAD del motor, el sello de la suite tampoco vale. Las
   comprobaciones del cierre (L1, PS, S y PP) van por sus vias productivas, conservando el
   rc real y la salida de cada una. Un fallo sigue siendo fallo.
4. Declarar en el informe que fases no quedaron verificadas automaticamente y que
   evidencia permite continuar; la declaracion cita literalmente el messageId del
   usuario de la desviacion -- sin ese messageId no hay declaracion valida.
5. Escribir el recibo manual unicamente en
   `.agent/runtime/pipeline_close/receipt_{derived_repo}_{sha}.json`, con la marca de
   `escrito a mano`, la declaracion de K/L2 y la evidencia de las fases ejecutadas. El
   lector canonico valida K/L2 como `DECLARADO` mediante el artefacto
   `.agent/runtime/pipeline_close/{pipeline_id}/declarations/{phase}.json`, cuyo schema
   real es `pipeline-phase-declaration-v1`, leido de `declared_phase.SCHEMA`. Esta via
   queda limitada a las fases K y L2 cuando el guard automatico esta ausente; si el guard
   automatico existe y falla, no lo sustituye. Solo opera cuando `reason == "guard-absent"`;
   aqui `reason` describe el resultado del guard ausente, no el campo libre de la
   declaracion. `declared_phase.py` y `check_pipeline_close_receipt.py` remiten a la
   validacion canonica. La cita de autoridad nombra, sin reimplementar sus reglas, los diez
   campos de autoridad que load_and_validate exige al cierre: `schema`, `pipeline_id`,
   `phase`, `verdict` (`DECLARADO`), `target_guard`, `target_sha` del motor, `reason`,
   `user_message_id`, `expires_at` y `sha256`.
6. Solicitar y verificar la frase literal del usuario para el HEAD exacto que se va a
   publicar. No hay push sin esa frase, y una frase ya consumida no se reutiliza; si el
   HEAD cambia tras la verificacion (Gate 2, rechazo non-fast-forward o cualquier otra
   causa) se exige una frase nueva sobre el HEAD nuevo.
   El push lo hace solo el wrapper, sobre las mismas raices que usa el cierre; tras
   publicar los dos repos sigue `close_pipeline --cierre-vuelo resume`, cuya fase P
   comprueba lo publicado y nunca empuja; un `git push` directo no deja registro y la
   fase P no da verde. Remite a la fase P del cierre para los veredictos concretos.
7. El unico refresco del estado es `close_pipeline resume`; las comprobaciones
   standalone no autorizan editar `state.json` a mano.

Esta seccion se retira o pasa a historico unicamente cuando WOT-2026-398b y WOT-2026-398c
esten integradas y verdes y el recibo reproducible deje de requerir escritura manual. la
retirada no se decide por un messageId aislado.

#### Extension: push a una rama con trafico concurrente de otras sesiones (2026-10-14)

> Este apartado es el mecanismo GIT reactivo (que hacer cuando la rama ya avanzo). La capa
> PROACTIVA previa -- avisar a las otras sesiones T3 antes de tocar una superficie compartida,
> coordinar suite/push y cierre de worktrees -- vive en
> `.agent/rules/common/t3_ade_coordination.md`.

**Gate 1 (nunca se relaja):** antes de que un commit propio EXISTA en cualquier rama
compartida, la suite canonica completa corre sobre ESE commit (regla de arriba, sin excepcion).

**Gate 2 (push con la rama remota avanzada por otras sesiones):** si, al intentar publicar un
commit YA VERIFICADO por el Gate 1, la rama remota avanzo con commits de otras sesiones, el
merge de esos commits se verifica asi:
- Si el merge es disjunto en ficheros (ninguno tocado por ambos lados) **y** el auto-merge de
  Git no reporta conflicto de texto: ademas de `ast.parse`/sintaxis de los ficheros que SI
  cambiaron y confirmar que no quedan marcadores de conflicto (`<<<<<<<`), se exige ADEMAS
  (i) ausencia de dependencia de import cruzada entre los ficheros tocados por cada lado, y
  (ii) que ninguno de los ficheros tocados sea una superficie transversal de alto blast radius
  (`conftest.py`, `pyproject.toml`, `uv.lock`, `.pre-commit-config.yaml`, `AGENTS.md`,
  `CLAUDE.md`, `bus/`, `runtime/`, `.agent/agents_config.py`). Si cualquiera de las tres
  condiciones falla, tratar como "mismo fichero compartido" (exige suite completa).
- Si el merge toca el mismo fichero en ambos lados: la suite completa SI debe correr antes de
  publicar -- nunca "suite focalizada" por `-k` (regla `-k` en `AGENTS.md` / [T1], WOT-2026-079d).
- El camino relajado del primer bullet NUNCA es alcanzable para el commit resultante de un
  MERGE: el `tested_commit_sha` del Gate 1 es el del commit padre, nunca el del merge commit.
  La "relajacion" ahorra la RE-suite solo cuando se demuestra ANTES de mergear que el merge es
  disjunto y seguro, nunca despues de que el merge commit ya existe.
- Si tras publicar el remoto volvio a avanzar (`non-fast-forward`), repetir el criterio arriba
  en la nueva ronda, sin acumular re-verificaciones completas solo porque ya se hizo una vez.

**Condiciones de rechazo del Gate 2 (default fail-closed):** el Gate 2 relajado NO aplica si
(1) no existe evidencia VERIFICABLE de que el lado entrante corrio su Gate 1 (`tested_commit_sha`
registrado, evento de bus, log de cierre citable -- no basta "presumiblemente"); (2) el lado
entrante toca una superficie transversal (lista arriba); (3) hay dependencia de import cruzada
entre los ficheros tocados por ambos lados; (4) el commit publicado es un merge commit cuyo
`tested_commit_sha` no coincide con el HEAD resultante; (5) han ocurrido 2+ intentos de push
rechazados consecutivos sin que ninguna ronda haya corrido la suite completa sobre el estado
integrado. El default es FAIL-CLOSED: el Gate 2 relajado es la excepcion estrecha, no el
comportamiento esperado por defecto.

**Alcance:** esta politica SOLO aplica a ramas o flujos donde exista, en algun punto del ciclo
de vida del commit, una verificacion equivalente a `assert_canonical_suite_green` (via
`--mark-ready` de un ticket formal, o via un registro explicito de `tested_commit_sha` en la
bitacora de un vuelo sin ticket). Sin esa evidencia, tratar como si el Gate 1 nunca se hubiera
verificado y exigir suite completa, sin excepcion.

**Riesgo residual declarado:** esta politica asume que cada sesion concurrente aplica su propio
Gate 1 antes de publicar. A diferencia de un equipo con CI real (que tiene un verificador
automatico TERCERO sobre el HEAD integrado), aqui no existe ningun verificador automatico
equivalente -- el riesgo es MAYOR que en un equipo con CI, no igual. `check_suite_freshness.py`
no es comparable: es local y depende de que `pre_handoff_guard` corra aguas abajo, lo cual no
ocurre en un push de vuelo sin ticket formal.

#### Política operativa de 24 h post-push (WOT-2026-369e)

1. Antes de abrir una ola, se declaran sus IM y TR, las cuentas y modelos que intervienen, el ticket, el FLT y sus dependencias. La ola no puede superar el tope vivo de 2 IM y 2 TR, ni combinar FLT que colisionen.
2. Las sesiones usan el marcador de contexto de la barrera de lecturas completas, con remisión por ID a WOT-2026-369d, y el principio de no-crecer, con remisión por ID a WOT-2026-127g; no se leen completos los paquetes, briefs ni listados T3, sino solo sus títulos y la Section 1 mediante lectura local acotada.
3. La hora de congelar la fija el plan de cada día (orden del usuario b62b22dc-eb83-4392-8248-11343a65d5a4, 2026-12-25). Si el plan no la dice: congelar a las 04:00 locales, rama de prueba hacia las 06:00 y frases de main y destino a las 09:30.
4. Solo una orden del usuario permite congelar motor y destino y ejecutar la receta de suite final. Esa receta exige cero builders y cero lentes vivos; un ensayo corto solo comprueba la secuencia y nunca declara la suite verde.
5. Se mide y conserva la duración real. Un intento abortado o una espera superior al límite operativo deja estado bloqueado y evidencia, nunca un verde por timeout; el límite se fija en la receta ratificada y no se deduce de un único snapshot.
6. Se exige una frase literal por repositorio: una para el motor y otra para el destino, ambas vinculadas al HEAD exacto. Si el remoto avanzó o aparece un rechazo non-fast-forward, se exige una frase nueva; una frase consumida no se reutiliza.
7. La memoria consolidada se presenta con el push; el push único y agrupado solo se realiza tras autorización humana explícita y, hoy, queda sin autorizacion de push vigente hoy porque faltan el ejecutor y una frase nueva del usuario.
8. Para K/L2, esta sección remite por ID a WOT-2026-239z y no repite sus reglas. El cierre manual no se presenta como GREEN y nunca se declara GREEN afirmativo.
