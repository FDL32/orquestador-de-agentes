# Protocolo de supervision de vuelo: relevo, autoridad y cuentas

> **Origen:** WOT-2026-136h; enmienda WOT-2026-241c (D5). Regla de cuenta y envios entre sesiones indexados y versionados aqui;
> autoridad, supervision y relevo solo indexados (X-09).

---

## 1. Alcance y fuentes

Este protocolo es la casa versionada de lo que antes vivia solo en datos de runtime
fuera de commit y en el idioma de la mensajeria entre sesiones.

**Fuentes del diseno:**
- La regla de cuenta se transcribe del bloque `quota` del roster y
  `REGLA_CUENTA_vigente.md` (solo lectura; no se editan por commit).
- Los envios entre sesiones se basan en `t3_thread_send` (herramienta MCP, no un programa).
- La autoridad, supervision y relevo viven en `prompts/t3_role_session_relief.md`
  (seccion 11): este documento los INDEXA por seccion y por campo de datos,
  no los repite (X-09).

**NON-GOAL:** Enviar mensajes reales ni un transporte MCP (eso es `t3_thread_send`,
herramienta del agente). Editar el roster vivo, el registro, o `REGLA_CUENTA_vigente.md`.

---

## 2. Autoridad

**Hogar normativo:** `prompts/t3_role_session_relief.md` seccion 11
("Autoridad, supervision y relevo de la coordinadora", subsecciones:
"Precondicion mecanica", "Tabla de funciones", "Regla de supervision estructural",
"Cierre al relevar", "Decision sobre un `SALIENTE_MUERTO`", "Resolucion de la
coordinadora por un implantador", "Fuente de la cadena").

**Campos de datos:**
- Roster: `active_roles.orquestador`, `active_roles.supervisor`, `active_roles._schema_note`.
- Registro: `cadena_consulta` (fuente de la cadena de supervision, solo consistencia).

**Clausula canonica de autoridad de ordenes del usuario.**

- [USUARIO] R1: Una orden posterior y explicita del usuario prevalece sobre una anterior.
- [USUARIO] R2: Un bloqueo por orden del usuario exige antes comprobar los mensajes recientes del usuario en el hilo de la coordinadora. La forma es `PYTHONUTF8=1 PYTHONIOENCODING=utf-8 python scripts/flight/user_msgs.py <hilo con prefijo mcp:> <ISO UTC de inicio>`; exige rc 0 y la linea final `user msgs: N`.
- [DERIVADO, confirmado por el usuario, mensaje 661f5a8c-80a5-4274-a626-92ebc5696848] La orden posterior prevalece en la medida en que contradiga o revoque la anterior; si no es seguro que la contradiga o revoque, o su alcance, no se levanta el veto, se comprueba R2, si persiste se pregunta y quedan pendientes solo la accion no resuelta y sus dependientes, se continua el trabajo independiente. La falta de respuesta no es autorizacion.
- [DERIVADO, confirmado por el usuario, mensaje 661f5a8c-80a5-4274-a626-92ebc5696848] un mensaje generico como continua o sigue solo autoriza una accion irreversible o vetada antes si su contexto establece sin ambiguedad una orden explicita para esa accion y la revocacion del veto aplicable; si no, procedimiento de duda.
- [DERIVADO] Si rc != 0, hay timeout, salida vacia, SALIDA PARCIAL o herramienta ausente, el resultado es NO MEDIDO: la accion vetada no se ejecuta, se continua con lo no vetado, se reintenta y se escala AL USUARIO. El control positivo exige rc 0, `user msgs: N` y un mensaje conocido del hilo.
- [DERIVADO] El inicio es createdAt UTC de la orden aplicada; se registran intervalo, rc y sha12, sin usar "lo MAYOR" ni N.
- [DERIVADO] R2 alcanza el hilo de la coordinadora, el hilo emisor y la coordinadora anterior si hubo relevo en la ventana.
- [DERIVADO] Una duda o bloqueo de autoridad detiene solo la accion afectada y sus pasos dependientes; se registra la pregunta al usuario y se continua con el trabajo avanzable.

---

## 3. Supervision estructural

**Hogar normativo:** `prompts/t3_role_session_relief.md` seccion 11
("Regla de supervision estructural").

**Campos de datos:**
- Roster: `active_roles.supervisor` (supervisora directa),
  `cadena_contexto` (lista, nivel 1 del roster), `excepcion_supervisor` (si existe,
  solo cuando hay excepcion vigente), `predecessor_threadId`.
- Registro: `cadena_consulta` (posicion 1 = supervisora directa).

---

## 4. Relevo

**Hogar normativo:** `prompts/t3_role_session_relief.md` (secciones 2-9):
"Clases de fallo", "Tercer discriminador: cupo/cuenta agotada", "Arbol A/B por
ranura con umbral configurable", "Progreso observable", "Checkpoint continuo",
"Preflight del relanzo", "Plantilla del sucesor", "Verificacion de la
coordinadora", "Self-hop del orquestador", "Cadena de ancestros".

**Campos de datos:**
- Roster: `active_roles.<rol>.estado` (ACTIVO, PENDIENTE_ACK, SALIENTE_MUERTO),
  `active_roles.<rol>.threadId`, `predecessor_threadId`.
- Registro: `cadena_consulta` (consulta escalonada),
  `roster_changes.jsonl` (evento `ancestor_unavailable`).

---

## 5. Regla de cuenta (contrato)

### Autorizacion de relevos encadenados (WOT-2026-153z)

La autorizacion de cadena es una capacidad separada de la regla de cuenta y
solo cubre el relevo de la coordinadora. El snapshot estructurado vive en
`autorizacion_cadena.json`; su procedencia se revalida contra el mensaje real
antes de cada consumo. El contador efectivo se deriva de las lineas
append-only de `roster_changes.jsonl`, nunca de un JSON mutable por la parte
interesada. El ledger de consumo compuesto `(messageId, step)` es
`autorizacion_cadena.ledger.jsonl` y se mantiene separado de
`PushAuthorityLedger`.

El rotador versionado es `scripts/flight/rotate_coordinator_real.py`; sus datos de
entrada se ven con `rotate_coordinator_real.py --help`. Las fases las ejecuta la
supervisora anterior al relevo: la fase A comprueba con el guard del roster que
`--actor-thread` es el hilo del supervisor, y la fase B y la vuelta atras exigen el mismo
`--actor` y `--actor-thread` que anoto la fase A (repetir una B ya cerrada no cambia
roster ni registro). `--approved-by` admite `user-msg:<messageId>`, que se contrasta con
los mensajes del usuario, u `order:<documento>#<ancla>`, del que solo se mira que exista
`diseno/<documento>.md`.

La fase A real no empieza si el paquete de relevo no es conforme. Antes de escribir copia
`flight_roster.json`, `session_registry.json` y `roster_changes.jsonl` a `--backups-dir`,
con el sufijo `.pre_rotacion_<codigo entrante en minusculas y sin guiones>`. Despues
instala la entrante en roster y registro a la espera del ACK, pasa la saliente a
supervisora y escribe el diario `relevo_journal.json`. La fase B recibe del ejecutor la
medicion del ACK y solo entonces marca `ACTIVO`: lee el recibo `diseno/RECIBO_ACK_<codigo
entrante>.json` (o el de `--ack-receipt`), que en el vuelo real la herramienta no crea, y
lo exige dentro de los 900 s desde la fase A. Exige ademas que conste en T3 un envio de
la entrante posterior a la fase A: si no consta, o T3 no se puede leer, B sale con rc 3
sin escribir, y se repite cuando haya enviado. Solo si ese envio no puede constar se usa
`--ack-sin-t3 MOTIVO`: completa B sin el, no sin el recibo, y anota causa y motivo en el
diario y en `roster_changes.jsonl`. El recibo lleva `relevo_id`, los hilos y codigos de
las dos sesiones, `actor_thread`, `actor_code`, `ack_ts`, `nonce` y `by`. Si B quedo a
medias con el ACK ya aceptado, se repite B. La fase A tambien se niega, antes de copiar
nada, si roster, registro o diario no estan como espera.

Si el ACK falta o llega tarde, B rechaza sin cambiar roster ni registro. Vencidos los 900
s, y si B no empezo, `--rollback` los restaura desde el diario: exige el mismo ejecutor,
las copias intactas y el roster como lo dejo la fase A; `roster_changes.jsonl` no se
recorta, gana una linea. `--rehearsal` ensaya las dos fases sobre copias de esos tres
ficheros y del diario, si lo hay, con un ACK que fabrica el propio ensayo y sin mirar T3;
deja copias en `--backups-dir`, asi que no se le da la carpeta de un relevo real.

Si la fase A falla a mitad, deja roster, registro y diario como estaban y dice `FASE A
FALLIDA Y RESTAURADA`. Si dice `FASE A FALLIDA SIN RESTAURAR`, o si el proceso se corta
(Ctrl-C o matado) antes de escribir el diario, no se repite la fase A: se para, se
conservan las copias y se avisa al usuario. Ese corte no lo deshace ninguna orden:
`--rollback` no restaura, aunque diga que ha aplicado (lee un diario anterior).

Cada fase, mientras corre, deja un marcador `relevo.lock` y se rechaza si ve otro rotador
vivo o una suite canonica viva de otro worktree (la salida es
`--force-rotacion-con-suite-viva`, con motivo). El marcador vive en el `.git` del motor
(`agent-runtime/`), el mismo sitio que miran el corredor de pytest, la cola y la puerta; el
motor sale de `motor_destination_link.json` y, si ese enlace no lleva a un repositorio git,
la fase se rechaza sin escribir nada. Un ensayo o una copia fuera de `.agent/runtime/flight/`
lo deja en su propia carpeta. Quien pide turno de pytest con la opcion de espera del corredor
espera a que acabe el relevo; sin ella sale con rc 76. Cada fase suelta su marcador al
acabar, tambien la A: entre A y B no hay marcador vigente. Si no puede soltarlo, lo dice por
stderr y deja de contar cuando muere su proceso. El escritor del roster no lo mira. La
herramienta no usa la autorizacion de cadena: la lee `scripts/ensemble_dispatch.py`, y su
caducidad y su tope de doce horas los mira
`scripts/flight/verify_user_authorization.py`. El ledger
`autorizacion_cadena.ledger.jsonl` y sus locks no se borran ni se editan a mano, ni se
rehabilita un paso consumido. La separacion de treinta minutos y el tope de doce pasos no
los aplica nadie.

La regla de cuenta define cuando mover un hilo entre cuentas: `cuenta preferida`
y `cuenta de refugio` (con `proveedor de cuenta de refugio`). Este documento
define el CONTRATO de la regla vigente; los numeros de la politica de cuenta se
declaran como "valores vigentes a 2026-10-30 en el roster", sin copia
ejecutable (ningun codigo ni prompt los lee de aqui).

- `REGLA_CUENTA_vigente.md` y el bloque `quota` del roster pasan a ser punteros a
  este contrato; este fichero es el contrato y declara los valores a la fecha.
  Este protocolo no edita el roster ni retira `REGLA_CUENTA_vigente.md`: mientras
  no se retire, vale la clausula de `numbers_source` (ver "Precedencia ante
  discrepancia").
- La `cuenta preferida` y la `cuenta de refugio` viven en el roster
  (`quota.account_policy.preferred_account`, `quota.account_policy.harbor_account`);
  el `proveedor de cuenta de refugio` vive en
  `quota.account_policy.provider_map`.

### Valores vigentes a 2026-10-30 en el roster

| Campo de la politica | Valor | Fuente |
|---|---|---|
| soft_freeze_block_pct | 101 | roster `quota.soft_freeze_block_pct` (umbral soft: ver P1) |
| hard_stop_block_pct | 101 | roster `quota.hard_stop_block_pct` (umbral hard: ver P1 y "Precedencia ante discrepancia") |

**Nota de enmienda 2026-11-28 (D5):** las demas filas se retiraron porque la
salida solo ocurre al agotarse y la vuelta ocurre al reset; los cortes intermedios
ya no gobiernan movimientos. Ningun codigo ni prompt lee estos numeros desde el
protocolo; el dato vivo sigue siendo el roster.

### Umbrales de relevo por contexto (fuente de cifras: flight_roster.json)

Este bloque distingue un aviso de preparacion de una alarma fuerte.
`flight_roster.json` puede declarar `ctx_umbrales` con la unica clave
`prepare_at`, que debe ser un entero mayor que 0 y menor que 550000; cualquier
otra forma es un fallo nombrado. `prepare_at` produce PREPARA solo cuando es
menor que 550000. El hito P39 es fijo en 550000 tokens o la primera
compactacion, lo que ocurra antes. Sin `ctx_umbrales` no hay PREPARA por
defecto. El roster manda sobre toda prosa: este bloque fija semantica, no
cifras. PRECEDENCIA: el roster vivo manda sobre cualquier prosa de este bloque.
La deuda M-7 queda cubierta por WOT-2026-226e.

### Clauses de la regla

Las clausulas P1 a P8 se aplican en este orden de precedencia.

- **P1 Umbrales (`quota`):** los dos umbrales y su efecto se transcriben LITERAL de
  cada fuente; las fuentes NO coinciden en el efecto del umbral hard (ver "Precedencia
  ante discrepancia"). Los numeros son los de la tabla de valores vigentes.
  - Umbral soft, roster `quota.action_soft`: "FREEZE de tickets nuevos: las sesiones
    terminan el ticket en curso y paran".
  - Excepcion del umbral soft, roster `quota.reserve_for_orquestadora`: "la orquestadora
    para sus propios bucles en soft; conserva margen para cerrar e integrar".
  - Umbral hard, roster `quota.action_hard`: "mover PRECEDE a interrumpir: si hay
    refugio valido (cuenta de refugio no agotada y lectura fresca, stale=false) se mueve
    el hilo segun account_policy; t3_thread_interrupt de implantacion y triaje si NO hay
    refugio valido o la lectura esta stale o nula; el ticket queda aparcado con su estado
    escrito".
  - Umbral hard, `REGLA_CUENTA_vigente.md` P1: "interrupt de implantadores, precede
    a todo".
- **P2 SALIR (solo al agotarse):** AGOTADA = alguna ventana (5h o semanal) marca 100%
  o un hilo se para por limite de uso. Hilo de implantacion o triaje en cuenta preferida
  y preferida AGOTADA -> mover TODOS los hilos de esos tipos a refugio AHORA, tambien por
  la ventana semanal (el dwell NO aplica a salir); ningun valor por debajo del agotamiento
  mueve un hilo. Si ambas cuentas estan agotadas: no mover, suspender el despacho y
  avisar a la supervisora directa de la coordinadora.
- **P3 VOLVER (al reset):** los hilos en refugio por agotamiento vuelven TODOS a la vez al
  reset de la ventana agotada mas 60 s, con lectura fresca (stale=false, no nula) y solo
  si la cuenta preferida queda por debajo de 85% en esa ventana (P7 punto 5); si no baja,
  se reintenta y despues se avisa; hilo no running (hueco natural); tras salir se espera
  al reset (roster `quota.account_policy.after_leave_wait_until_reset`). La coordinadora
  mueve y REVIVE; la supervisora verifica en su latido. Mecanismo:
  `docs/protocol/ciclo_cuentas_madre_hija.md`, NORMA SIN CABLEAR hasta WOT-2026-241b.
- **P4 sin banda intermedia:** entre el arranque y el agotamiento no se mueve ningun hilo,
  sea cual sea el porcentaje (sin cambio a 60, 80, 90 ni 95); los hilos se mueven en
  bloque, nunca de uno en uno. Orden de movimiento (roster
  `quota.account_policy.move_order`): implantacion y despues triaje.
- **P5 Fail-closed:** monitor stale, nulo o con error; proveedor no mapeado; hilo
  fuera de alcance -> no mover y anotar (roster `quota.account_policy.stale_fail_closed`).
  Nunca inventar valores.
- **P6 Registro y aviso en cada movimiento:** ledger, una linea en `roster_changes.jsonl`
  (by/change/detail/reason) y aviso por `t3_thread_send` (mode=queue, prefijo `mcp:`)
  al hilo movido. `t3_thread_configure` aplica en el PROXIMO turno.
- **P7 Verificacion:** DOS lecturas: la configuracion del hilo
  (`t3_thread_configuration`) y el proveedor efectivo del SIGUIENTE run
  (`recentRuns[0].providerInstanceId`) sin `parent_not_active`. Si falla: VOLVER y
  avisar al usuario.
- **P8 Frontera:** el cambio de host del Manager no altera un despacho ya
  lanzado; se acepta fuera de frontera de ticket SOLO con el hilo no running; nunca
  durante un turno de verificacion de commit (roster `quota.account_policy.apply_at`).

### Cuando se mira cada umbral

- `quota.check_every` (roster): "cada latido de la orquestadora y antes de autorizar
  un ticket nuevo". El roster fija esa UNICA cadencia para el bloque `quota`: no
  declara una cadencia distinta por umbral, de modo que se mira el umbral soft y el
  hard en la misma comprobacion.
- El `block_pct` que se compara es el maximo de las ventanas (5h y semanal) de la
  cuenta donde corre el hilo (`quota.account_policy.block_pct_definition`).
- P5 (fail-closed) rige la lectura: monitor stale, nulo o con error no autoriza a
  mover.

### Alcance

- Se mueven solo los hilos que gobierna la coordinadora: implantacion y triaje si hay
  uno vivo (se comprueba con `t3_thread_list`, NO con el registro de sesiones, que
  esta desfasado).
- Sobre implantacion y triaje, P2 SALIR y P3 VOLVER los aplica el latido de la
  coordinadora vigente, que se resuelve leyendo `orquestador_activo` del registro de
  sesiones; no se nombra una sesion concreta.
- NUNCA sesiones supervisoras ni asentadas.
- La coordinadora y la supervisora corren en cuenta de refugio y no son sujeto de
  movimiento (roster `quota.account_policy.coordinator_policy_ref`); la coordinadora no
  se mueve a si misma ni la mueve la supervisora.
- **CUENTAS CODEX** (orden del usuario a24ebc35, 2026-11-28): los lanzamientos codex
  (implantadores, revisores, lentes y subagentes) alternan entre las dos cuentas codex
  del vuelo para un consumo parejo; cada cuenta se mide por separado con la sonda de
  codex (una medicion por directorio de codex). NORMA SIN CABLEAR hasta WOT-2026-241e:
  hasta entonces la coordinadora elige la cuenta de cada lanzamiento a mano.

### Estado de las fuentes

`REGLA_CUENTA_vigente.md` (fuera del repo) y el bloque `quota` del roster (runtime,
fuera de commit) son las dos fuentes de las que se transcribe este contrato. El
roster YA contiene `quota.account_policy` (el dato vivo de los numeros y de la
politica de movimiento); este ticket no edita el roster ni retira
`REGLA_CUENTA_vigente.md`.

Desde 2026-11-28 la orden del usuario D5 prevalece sobre REGLA_CUENTA_vigente.md
para los hilos de implantacion y triaje.

Cuando el roster declara `quota.account_policy.account_sources`, cada cuenta declara
la fuente de su medicion de cupo; las hijas de ese mapa son nombres de cuenta y se
consideran exentas por su ruta completa, mientras que el nodo padre queda indexado.

**No transcrito (sigue en la fuente, por seccion):** el objetivo de la regla (estar en
la cuenta preferida siempre que tenga cupo y usar la de refugio cuando no lo tenga), la
nota de que el mapa cuenta-proveedor (`quota.account_policy.provider_map_status`) es una
inferencia por comportamiento no verificada
por la configuracion oficial (seccion "Cuentas y proveedores"), "Lo que esta regla NO
decide" y el latido de reset con su invariante de latidos (seccion "Latido de reset" y
la enmienda de la coordinadora). Tampoco se transcribe la frase de procedencia de P1
("Los dos son del roster y no se redefinen aqui"): no es una condicion, porque la tabla
de valores y P1 ya citan el roster. Del bloque `quota` del roster no se transcribe
`quota.account_policy.supersedes_cc_watch` (alcance de una regla personal del usuario,
fuera del repo, que la fuente ya cubre en "Lo que esta regla NO decide"), ni los
metadatos del bloque `quota` (`source`, que es el comando del monitor y una ruta de
maquina, `version`, `updated_at` y `updated_by`) ni la nota de esquema "sin claves de
rol" de `quota.account_policy.scope`.

**Adaptaciones al transcribir (declaradas):** el protocolo no nombra sesiones ni cuentas
(N5), asi que (1) el aviso de P2, que la fuente dirige a una sesion nombrada, se escribe
como "la supervisora directa de la coordinadora (cadena de supervision del roster)";
(2) en P4 el hilo de cebo, que la fuente nombra, queda como "un solo hilo de cebo"; (3)
en P8 se omite el parentesis explicativo de la fuente sobre el canal del despacho: no es
una condicion; (4) el Alcance de la fuente y la cola de `numbers_source` nombran sesiones
concretas: el protocolo no las nombra y las sustituye por "NUNCA sesiones supervisoras ni
asentadas" y por la descripcion de la fuente; (5) en P6 la fuente nombra el fichero del
ledger: el protocolo no lo transcribe, porque la ruta del ledger va siempre por argumento
(seccion 6).

### Indice de campos de quota

Cada clave del bloque `quota` del roster, con su ruta completa entre comillas invertidas,
y donde se desarrolla en este protocolo. `No transcrito` remite a la declaracion de
"Estado de las fuentes". `exenta (padre)`: las dos claves hijas de
`quota.account_policy.provider_map` son un nombre de cuenta y de proveedor (N5), y las
hijas de `quota.account_policy.account_sources` son nombres de cuenta, asi que no se
escriben aqui y las cubre la fila de su padre. El indice es una fotografia a
2026-10-30 de las claves, no de sus valores: el dato vivo sigue siendo el roster, y ningun
prompt lo lee de aqui. Solo un chequeo de solo lectura,
`scripts/flight/check_quota_index_drift.py`, compara estas claves con el roster vivo en el
cierre de sesion y AVISA de la deriva; no corrige ni el indice ni el roster.

| Clave de `quota` (ruta completa) | Donde se desarrolla |
|---|---|
| `quota.source` | No transcrito |
| `quota.check_every` | Cuando se mira cada umbral |
| `quota.soft_freeze_block_pct` | Valores vigentes |
| `quota.hard_stop_block_pct` | Valores vigentes |
| `quota.action_soft` | P1 |
| `quota.action_hard` | P1 |
| `quota.reserve_for_orquestadora` | P1 |
| `quota.account_policy` | Estado de las fuentes |
| `quota.account_policy.scope` | Alcance; No transcrito (nota de esquema) |
| `quota.account_policy.provider_map` | Seccion 5 (contrato); sus claves hijas: exenta (padre) |
| `quota.account_policy.account_sources` | Estado de las fuentes; sus claves hijas: exenta (padre) |
| `quota.account_policy.provider_map_status` | No transcrito |
| `quota.account_policy.preferred_account` | Seccion 5 (contrato) |
| `quota.account_policy.harbor_account` | Seccion 5 (contrato) |
| `quota.account_policy.block_pct_definition` | Cuando se mira cada umbral |
| `quota.account_policy.after_leave_wait_until_reset` | P3 |
| `quota.account_policy.stale_fail_closed` | P5 |
| `quota.account_policy.move_order` | P4 |
| `quota.account_policy.apply_at` | P8 |
| `quota.account_policy.supersedes_cc_watch` | No transcrito |
| `quota.account_policy.coordinator_policy_ref` | Alcance |
| `quota.account_policy.numbers_source` | Precedencia ante discrepancia |
| `quota.account_policy.regla` | Precedencia ante discrepancia |
| `quota.account_policy.version` | No transcrito |
| `quota.account_policy.updated_at` | No transcrito |
| `quota.account_policy.updated_by` | No transcrito |

### Precedencia ante discrepancia

La orden del usuario D5 (2026-11-28) manda sobre el fichero externo y sobre cualquier
valor de este bloque que difiera de D5; el fichero externo queda historico y retirarlo
es deuda de la coordinadora. Esto prevalece sobre el fichero externo y sobre cualquier
valor del bloque, incluida la clausula de `quota.account_policy.numbers_source`.
La clave `quota.account_policy.regla` desarrolla esta precedencia.

### Huecos detectados

- **RESUELTO: efecto del umbral hard.** D5 (2026-11-28) fija que mover PRECEDE a
  interrumpir cuando existe refugio valido; si no existe, la lectura esta stale o es
  nula, se interrumpe y el ticket queda aparcado con su estado escrito.
- **RESUELTO: lectura stale o nula.** P5 conserva el fail-closed para el movimiento
  ordinario ("monitor stale, nulo o con error; proveedor no mapeado; hilo fuera de
  alcance -> no mover y anotar"); P1 gobierna el caso hard y ordena interrumpir cuando
  no hay refugio valido o la lectura esta stale o nula.
- **ABIERTO: escrituras concurrentes del ledger.** El helper no serializa: sin lock,
  dos `record` simultaneos pueden intercalar y `check` y `record` no son atomicos (ver
  seccion 6, "Limite: sin serializacion de escrituras"). El helper es ADVISORY y el
  agente decide; la mitigacion posible es otro ticket y no se admite aqui.
- Lectura no vinculante de la supervisora directa (opinion, no decide): el roster
  deberia ganar, porque `REGLA_CUENTA_vigente.md` se declara interina y los numeros de
  los umbrales son del roster.
- Duda sobre el alcance de `numbers_source`: resuelta por D5, que prevalece sobre el
  fichero externo y sobre cualquier valor del bloque que difiera de D5.

---

## 6. Envios entre sesiones

La mensajeria entre sesiones tiene un camino que se puede comprobar. Un script
no envia mensajes: `t3_thread_send` es una herramienta MCP del agente. El helper
de este modulo (`scripts/flight/send_with_ledger.py`) VALIDA antes y REGISTRA
despues.

### Prefijo del destino

El threadId del supervisor debe tener el prefijo `mcp:`. Lo valida la funcion
compartida en `scripts/flight/thread_id.py` (`has_mcp_prefix`): la valida el
escritor, el guard del roster en el supervisor y el helper en el destino de un
envio (clave `a`). Es el unico fichero de `scripts/` con el literal `"mcp:"`
como prefijo exigido; el escritor, el guard y el helper la importan.

### Modos

El parametro `mode` de `t3_thread_send` admite (segun el esquema real de la
herramienta): `auto`, `queue`, `steer`, `restart`. El helper valida que el modo
sea uno de este conjunto cerrado.

### Un unico intento ante `parent_not_active`

Ante un fallo `parent_not_active`, `check` rehusa cualquier reintento
(cero reintentos). La verificacion se hace LEYENDO el ledger: si existe un
registro previo con `resultado = "parent_not_active"` para el mismo `mensaje_id`,
`check` retorna rc 1.

Un registro previo `enviado` NO es terminal: el ledger es un registro, no una
maquina de estados.

Ante otros fallos (`thread_not_found`, `error`), `check` autoriza UN reintento,
rehusando cuando ya hay dos registros fallidos del mismo `mensaje_id`.

**Orden de prioridad de las reglas:** primero `parent_not_active` (rehuso),
despues `enviado` (no terminal, autoriza), despues otros fallos con tope de 2
de `thread_not_found` y `error`. Un `resultado` fuera del vocabulario cerrado
no cuenta como fallo.

### Codigos de salida del helper

- `check` / `record`: `0` = autorizado / escrito; `1` = rehusado (razon por
  stdout); `2` = uso o argumentos invalidos o error de entorno (p. ej.
  `thread_id.py` no cargable, o un ledger que existe y no se puede abrir para
  anexar: en ambos casos no se escribe nada).
- Nunca `3`, que en los `check_*` del repo significa "no aplica".

### `check` exige `--a` y `--modo`

Ambos son argumentos obligatorios (`required=True`); su ausencia produce rc 2.

### `record` rehusa rc 1

Cuando el destino no tiene prefijo `mcp:`, el modo o el `resultado` estan fuera
del vocabulario cerrado, o falta `by` o `mensaje_id` (no vacio).

### `rc 2` = error de entorno

`thread_id.py` no cargable (p. ej. modulo ilegible, error de import), o ledger
que existe pero no se puede abrir para anexar (permisos, directorio en vez de
fichero): en ambos casos `record` no escribe nada y la causa va por stdout.

### Ruta del ledger siempre por argumento

Nunca por valor de defecto. Tanto `check` como `record` requieren `--ledger`.

### El agente envia

El helper no envia: el agente usa `t3_thread_send` (MCP tool). El helper:
- `check`: lee el ledger y devuelve autorizado o rehusado.
- `record`: anade UNA linea de esquema fijo al ledger.

### Limite: sin serializacion de escrituras

El helper no toma ningun lock. Dos `record` simultaneos sobre el mismo ledger pueden
intercalar sus escrituras, y `check` y `record` no son atomicos entre si: dos agentes
pueden ejecutar `check` antes de que ninguno registre y recibir ambos "autorizado". El
helper es ADVISORY: valida y registra, y el agente decide si envia. Una mitigacion
(lock o escritura atomica) seria otro ticket; este protocolo declara el limite y no lo
resuelve.

---

## 7. Ledger de envios

### Esquema fijo (9 claves)

Cada linea del ledger tiene exactamente estas claves:

```
ts, by, a, modo, resultado, error, providerInstanceId, mensaje_id, nota
```

- `ts`: timestamp UTC (lo pone SIEMPRE el reloj del helper, nunca un argumento).
- `by`: actor que registra (argumento obligatorio, no vacio).
- `a`: destino (threadId, con prefijo `mcp:`).
- `modo`: modo de envio (`auto`, `queue`, `steer`, `restart`).
- `resultado`: `enviado`, `parent_not_active`, `thread_not_found`, `error`.
- `error`: descripcion del error (si hay).
- `providerInstanceId`: instancia del proveedor (si hay).
- `mensaje_id`: identificador del mensaje.
- `nota`: nota libre.

### Politica legacy

El ledger vivo mezcla muchos conjuntos de claves (cientos de textos libres de
antiguo). La politica legacy se mide por CONJUNTO DE CLAVES, nunca por conteo:
una linea es legacy si su conjunto de claves difiere del fijo. La clave `threadId`
no existe como campo en el ledger vivo (el destino va en `a`).

El validador (`scripts/flight/validate_ledger.py`) informa las lineas legacy sin
bloquear: rc 0 incluso con legacy; rc 2 solo si el fichero no se puede leer.

### Casos degenerados

1. **Ledger inexistente:** `check` AUTORIZA (no hay intentos previos) y `record`
   lo crea. El validador sale rc 2 (ilegible). Ante un ledger inexistente o ilegible el
   helper es ADVISORY: `check` autoriza y no sale rc 2.
2. **Ledger vacio:** `check` autoriza. El validador informa 0 lineas, rc 0.
3. **Linea con JSON invalido:** `check` la IGNORA al contar intentos. El validador
   la cuenta como no-JSON.
4. **Ultima linea sin `\n`:** se lee bien (`splitlines`); `record` la completa con
   salto antes de anadir.
5. **`mensaje_id` repetido:** la regla de un unico intento ante `parent_not_active`
   se aplica sobre los registros del mismo id (ver seccion 6).
6. **`ts` y `by`:** `ts` lo pone el reloj del helper; `by` es argumento obligatorio
   no vacio (regla ya fijada).

---
