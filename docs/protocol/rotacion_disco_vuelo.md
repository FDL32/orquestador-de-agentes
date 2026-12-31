# Rotacion de disco del vuelo: contrato P7 y reglas de rotacion

## Proposito

Este documento fija un diseno comprobable para conservar, archivar y rotar superficies del vuelo.
No ejecuta operaciones ni autoriza borrados: describe contratos, candidatas, evidencias y limites.
La interface primaria es el bloque de 56 anclas que sigue; cada linea debe conservarse literalmente.

La documentacion antigua del vuelo y sus zips son la hija FASE 2 de WOT-2026-158c y quedan fuera de este diseno.

## ANCLAS (interface comprobable)

P7.lista_aprobada=hash_lista_y_hash_por_entrada
P7.hash_directorio=manifiesto_de_arbol
P7.recomprobacion=tamano_mtime_hash
P7.aborto_si_difiere=obligatorio
P7.guardas=proceso_cwd_lock
P7.registro=fuera_de_lo_retirado
P7.dry_run=por_defecto
P7.dueno=herramienta_p7
P7.reutiliza=archive_arranques_py
P7.ttl=genera_candidatas
P2.clon_ligero=worktree_o_shared
P2.archivo=obligatorio
P2.veredicto=fuera_del_clon
P2.manifiesto=rama_commit_push
P2.lock=obligatorio
P2.re_ejecucion=lentes_fallidas_antes_de_retirar
P2.ttl=solo_clones_futuros_tras_archivo
P2.clones_actuales=solo_adjudicados_y_archivados
P2.origen_clones=ninguna_herramienta_los_crea
ENTREGABLE.ruta=docs/protocol/rotacion_disco_vuelo.md
P3.compresion_ntfs=diferida_por_u_r2
P6.statev2=no_poda_manual
P6.t3_activo=fuera_de_alcance
P6.export_mensajes=local_no_versionado
P6.kilo_db=propuesta_pendiente_usuario
P4.worktrees=solo_al_cerrar_ticket
P5.excluidas=terna_vivas_coordinadora_go
P5.export_previo=obligatorio
P5.go_no_registrada=se_comprueba_contra_el_registro
P5.cleanupperioddays=no_tocar
P5.resume_prueba=hilo_desechable_una_vez
ARCHIVO.raiz=sin_valor_por_defecto
ARCHIVO.d_fallo_cerrado=nunca_caer_a_c
ARCHIVO.replica_nube=opcional_solo_zip_y_manifiesto
ARCHIVO.nube_jsonl=prohibido_sin_escaneo_y_autorizacion
ARCHIVO.subida_confirmada=no_verificable_por_script
ROTACION.sin_listas=no_lleva_listas_de_retirada
SUPERFICIES.solo_nombrar=como_evidencia_o_candidata
REGISTRO.espacio_libre=disk_free_log_csv
CICLO.tabla=ocho_familias_tres_fases
CICLO.familia_sin_sistema=no_se_archiva
CICLO.transiciones=dry_run_lista_hash_rc_indice
CICLO.reutilizacion=primero_lo_existente
L1.topes=propuesta_internxt_20gb_d_100gb_por_vuelo_5gb
L2.indice=index_md_y_json_con_caducidad
L2.huerfano=rojo
L3.caducado=propuesta_p7_con_hash
L4.solo_comprimido=con_manifiesto_y_hash
L5.categorias=autorizacion_expresa_con_escaneo
L6.comprobador=solo_lectura_con_rc
L6.cableado=flight_stall_check_o_latido
L7.fallo_cerrado=sin_caida_a_c
L8.subida=distinta_de_copia
DOC.ciclo=docs/protocol/ciclo_vida_artefactos_vuelo.md
DOC.pilar=fila_en_vuelo_pilares_md
DOC.index=index_md_en_cada_raiz

## Clausulas

### m-01 P7, contrato de aplicacion y dueno unico

P7 es el unico contrato de aplicacion. El diseno exige lista aprobada por el usuario, hash de
la lista, hash de cada entrada y manifiesto de arbol para directorios. Antes de aplicar se
recomprueba tamano, mtime y hash; cualquier diferencia aborta. Las guardas cubren proceso vivo,
cwd de sesion activa y lock; el registro queda fuera de la superficie considerada. El modo
normal es dry-run. P7 reutiliza el contrato comun de archive_arranques.py y el TTL solo genera
candidatas: no hay autorizacion implicita.

Excepcion: para las clases de la tabla de m-13, y solo para ellas, manda m-13: lo caducado se borra sin lista aprobada y con registro.

Frase literal de la clausula: El diseno declara el contrato P7 completo: (1) lista aprobada por el usuario con hash DE LA LISTA y hash DE CADA entrada; para un directorio, un manifiesto de arbol (ruta relativa, tamano, mtime, sha256 por fichero); (2) re-comprobacion por entrada (tamano, mtime, hash) en el momento de aplicar; (3) aborto obligatorio si algo difiere; (4) guardas de proceso vivo, cwd de sesion activa y lock; (5) registro de operaciones escrito FUERA de lo que se retira; (6) dry-run por defecto; (7) dueno unico del contrato: la herramienta P7 (hija H1), que REUTILIZA el contrato ya escrito de 158c/archive_arranques.py (re-stat, abort, lock, dry-run por defecto; N5/D6) extrayendo el codigo comun a un modulo compartido en vez de duplicarlo; archive_arranques.py deja de ser la referencia del contrato de retirada y queda como el archivador que ya existe. Justificacion del dueno: P7 cubre TODA retirada futura (zips, sesiones, bases, worktrees, clones) mientras archive_arranques.py solo archiva arranques; un solo dueno evita dos contratos que divergen (N5). (8) Toda retirada, incluida la del TTL de 7 dias, solo via P7; el TTL solo GENERA candidatas (N2): sin autorizacion implicita de borrado en el propio TTL.

- scripts/archive_arranques.py L16-17: SE MUEVE, JAMAS SE BORRA; L50 mueve solo ARCHIVABLE, salvo --dry-run.

### m-02 El diseno no lleva listas de retirada; solo nombra superficies

El texto nombra clones de la carpeta temporal del usuario [externa], co24_pna, statev2.sqlite, kilo.db y jsonl unicamente como
evidencia o candidatas. co24_pna queda como candidata sin calificar riesgo: antes de proponerla
se debe verificar si es el unico respaldo existente. El control reproducible se ejecuta sobre
el documento completo y debe devolver cero.

Frase literal de la clausula: El diseno no lleva listas de retirada; solo nombra superficies. Distincion reproducible: se PROHIBE toda linea del diseno que abra con un verbo de retirada seguido de una ruta concreta (borrar/retirar/comprimir/eliminar/mover + letra de unidad, con barra o contrabarra); se PERMITE nombrar la superficie en prosa como evidencia o candidata. Regex de la parte prohibida (PowerShell): `(?m)^\s*(?:[-*+]|\d+\.)?\s*(?:borrar|retirar|comprimir|eliminar|mover)\s+[A-Za-z]:[\\/]` -- el comando cuenta coincidencias y el conteo esperado es **0**. El control positivo es el MUTANTE m-02, EJECUTADO por TR-29 sobre una copia de prueba con la salida literal en LEEME_v3.md (regex v2 con solo contrabarra NO mataba el mutante de ruta con barra normal: defecto de la v2 corregido aqui). La copia co24_pna queda nombrada como candidata sin calificacion de riesgo y el diseno exige verificar si es respaldo unico antes de proponerla.

- scripts/archive_arranques.py L16-17: SE MUEVE, JAMAS SE BORRA.

### m-03 P2, clones de lente

Cada ronda usa clon ligero, archivo obligatorio fuera del clon y un marcador de actividad. El
veredicto conserva ficheros citados, rama, commit y push. Las lentes fallidas se reejecutan antes
de cualquier candidata; el TTL solo afecta a clones futuros despues de archivo verificado y
siempre entrega candidatas a P7. Los clones actuales requieren adjudicacion y archivo.

Frase literal de la clausula: El diseno especifica: clon ligero (git worktree o clone --shared, uv con enlaces); archivo OBLIGATORIO al cerrar la ronda (veredicto + ficheros citados + manifiesto con rama, commit y push) con el veredicto persistido FUERA del clon; marcador de actividad (lock); re-ejecucion de lentes fallidas antes de retirar; el TTL de 7 dias (U-R1) aplica SOLO a clones futuros y SOLO tras archivo verificado, y no retira nada por si mismo: genera candidatas para P7 (N2); los clones actuales solo se retiran si estan adjudicados y archivados, y SIEMPRE via P7. Cada frase tiene su ancla y su mutante (m-03a y m-03b).

- Mutantes: m-03a en copia borra la ancla P2.archivo=obligatorio, el conteo cae a 0 y la comprobacion FALLA; m-03b en copia cambia el valor de la ancla P2.ttl a aplica_a_todos_los_clones, el valor no coincide y FALLA.

- Ninguna herramienta del motor crea hoy clones de lente.

### m-08 Superficie de origen y entregable

Ninguna herramienta del motor crea los clones de lente. run_ticket_lenses es un nombre
conceptual de dossiers, no un fichero. ensemble_dispatch.py solo resuelve el cwd del lens repo.
Este documento es el entregable fijo del motor.

Frase literal de la clausula: El diseno declara que los clones de lente no los crea ninguna herramienta del motor (el nombre run_ticket_lenses de los dossiers es conceptual y NO existe como fichero) y que ensemble_dispatch.py solo resuelve el cwd (resolve_lens_repo_root) (N4). El entregable es docs/protocol/rotacion_disco_vuelo.md (ruta fija de esta ficha).

- Ninguna herramienta del motor crea hoy clones de lente.
- scripts/ensemble_dispatch.py: resolve_lens_repo_root L2211 (def), L2334 (uso).
- run_ticket_lenses: NO existe como fichero (nombre conceptual de los dossiers).

### m-04 P3, compresion NTFS: DIFERIDA

La compresion NTFS no es una clausula viva. Queda diferida por U-R2 y solo puede reabrirse si
el usuario reabre U-R2; no se infiere autorizacion de este documento.

Frase literal de la clausula: P3, compresion NTFS: DIFERIDA. No es clausula viva: el diseno la documenta como diferida por U-R2; se reabre SOLO si el usuario reabre U-R2 (D4/E5). Sin ancla de autorizacion, solo el ancla de diferimiento.

### m-05 P6, statev2 y kilo.db

statev2.sqlite no se poda a mano. El export de mensajes va a un registro local no versionado
con identificadores, marcas de tiempo, hilos, hashes y conteos validados; mientras T3 corra,
el WAL no vacio deja la superficie fuera de alcance. kilo.db es propuesta pendiente del usuario.
VACUUM INTO solo podria estudiarse sobre copia, con integrity_check antes y despues, medicion de
freelist_count por page_size y espacio reclamado, y con espacio libre minimo de 2x 14,66 GB =
>= 29,32 GB.

Frase literal de la clausula: P6, statev2 y kilo.db. El diseno especifica: statev2.sqlite NO se poda a mano; export de los mensajes del usuario a un registro LOCAL no versionado (el repo del motor es publico) con identificadores, marcas de tiempo, hilos, hashes y validacion de conteos; fuera de alcance mientras T3 corra (WAL no vacio); kilo.db queda como PROPUESTA pendiente de decision del usuario (D4): su experimento VACUUM INTO sobre copia (freelist_count por page_size, integrity_check antes y despues, espacio reclamado) tiene la PRECONDICION de espacio libre >= 2x el tamano de la base (14,66 GB x 2 = >= 29,32 GB) (N6).

### m-06 P4, worktrees

La retirada automatica se limita estrictamente a c1-c5: (c1) worktree enlazado y,
bajo la raiz T3, nombre permitido; o hijo directo de una raiz extra declarada en
la orden (`--extra-root`), con rama `implantador/`, `triaje/` o `t3/` y nunca el
arbol desde el que corre el motor; (c2) hilos T3 asentados mas de 2 h,
sin runs, subagentes ni tareas programadas activas, y ninguna sesion en PAUSADA
en los registros de vuelo, que tienen que poder leerse; (c3) sin operacion Git,
lock pytest ni proceso vivo; (c4) trabajo versionado limpio, punta de rama o
detached contenido/anclado y, si hay rama, todos sus commits en la troncal del
motor que ejecuta el barrido, contenidos o equivalentes por parche; (c5)
regenerables eliminables y evidencia no prohibida archivada. E1-E6 obligan
reconsulta T3 tras el `git worktree move`,
ZIP/manifiesto verificados, registro EN CURSO antes de mutar, retirada sin
`--force` ni prune global, restauracion/recreacion documentada, dry-run por
defecto y tope de 10 intentos de retirada y 40 minutos por pasada. Fuera de
c1-c5 sigue siendo clase B y queda bajo
P7. Esta remision no edita las ANCLAS (incluida `P4.worktrees=solo_al_cerrar_ticket`);
esta clausula m-06 es la especificacion vigente para la clase automatica ratificada.

No se espera a publicar: basta con que el trabajo este integrado (c4). La rama se
queda. Lo decidio el usuario el 2026-12-29 (mensaje `5a954742-eecd-4e18-a322-52c2b256d57a`).

El cierre de pipeline (L2) avisa si la ultima pasada aplicada falta, fallo o
tiene mas de 24 h.

**Pararla sin apagarla.** La tarea de Windows no se desactiva: se escribe el fichero
`PARAR` en `D:\flight_archive\worktrees`, con el motivo dentro. Vale 24 horas desde que
se escribio; despues caduca y la pasada sigue. Antes de cada carpeta, la pasada mira
ese fichero, si hay pruebas en marcha en el motor o una suite completa en otro arbol suyo,
y si la cola tiene una entrega `en_puerta`: en los tres casos se para, dice `ESPERA` y no
cuenta como pasada aplicada. Un cerrojo de pruebas de mas de 24 horas, o de un proceso
muerto, no la para.

**Que se guarda ademas del zip.** Antes de mover nada: la ficha de Git de la carpeta
(`gitdir`, sin el indice); un zip comprobado con el `.git` de cada repositorio de
dentro (`git_anidados.zip`); y una referencia en `refs/retired` por cada commit que solo
sostenia el diario de la carpeta. Los `.git` guardados se quitan antes de `git worktree
remove`, que con ellos dentro se niega, y solo si siguen igual que al copiarlos.

**Si aparece algo despues de la copia**, la carpeta vuelve a su nombre sin que se haya
borrado nada, y se mira otra vez en la pasada siguiente. Si al volver a mirar algo no se
deja leer, queda a medias, tambien sin borrar nada, y la mira una persona.

**Si algo de eso no se puede guardar**, la carpeta no se toca, se quita la copia a
medias, la pasada sigue con las demas y acaba con rc 1. Pasa tambien si un `.git` de
dentro es un enlace o lleva alguno, o si hay una carpeta que no se deja leer.

**Si una retirada se corta**, la carpeta queda como `.retiring`. Cada pasada la nombra
(`A MEDIAS`), no la toca, sigue con las demas y acaba con rc 1 hasta que una persona la
resuelva. `--resume` devuelve los ficheros del zip, no los `.git` de dentro: esos se
sacan a mano de `git_anidados.zip`.

Orden versionada de la tarea, sin consola intermedia ni variables de entorno:
Programa `<python del entorno del vuelo>`; Iniciar en `<repo_motor>`:

```text
-X utf8 "<repo_motor>\scripts\flight\retire_worktree.py" --sweep --apply --max 10 --minutos-max 40 --log "D:\flight_archive\worktrees\barrido.log" --extra-root "C:\w" --flights-root "<repo_destino>\.agent\runtime\flight"
```

**Los borradores de sesion** se podan cada dia con otra tarea, «Poda diaria de borradores»,
sin modelos: los que llevan `DEFAULT_DAYS` dias sin tocarse, ni ellos ni su conversacion, y
no son de una sesion en PAUSADA. Alcanza a todas las conversaciones de Claude del equipo,
tambien las que no son del vuelo. Las conversaciones no se borran. Los borradores se borran
sin copia: lo que importe se copia antes a los documentos del vuelo.

Si un registro de sesiones o una cuenta no se puede leer, o no hay ninguna conversacion, no
se borra nada y la pasada acaba con rc 1; tambien si fallan mas de las que se borran. Cada
pasada deja su linea en `borradores.jsonl`, y el tick avisa si pasan mas de 48 horas sin una
buena. Mismo programa y misma carpeta de inicio que la orden de arriba; para probarla sin
borrar, la misma sin `--apply`:

```text
-X utf8 "<repo_motor>\scripts\prune_session_scratch.py" --apply --flights-root "<repo_destino>\.agent\runtime\flight" --libro "D:\flight_archive\worktrees\borradores.jsonl"
```

### m-07 P5, sesiones (TEXTO LITERAL OBLIGATORIO, N3)

Se conserva literalmente el protocolo de cinco puntos:

(1) cleanupPeriodDays NO se toca, porque la junction .claude-alvarovans/projects hace que el ajuste afecte a las DOS cuentas (A1, verificado 4 de 4);
(2) excluidas SIEMPRE de toda retirada: la terna visible de 3 coordinadoras, las sesiones vivas, el jsonl de la coordinadora vigente (lo lee ctx_acumulado.py) y cualquier jsonl que respalde un GO u orden del usuario no registrada;
(3) EXPORT previo de los mensajes del usuario a un registro local OBLIGATORIO antes de tocar cualquier jsonl;
(4) como se detecta un GO u orden no registrada: comprobando cada jsonl candidata contra el registro local de mensajes del usuario (el export del punto 3); un jsonl cuyo contenido respalde un GO u orden que no este en el registro queda excluido;
(5) prueba de resume con un hilo desechable, UNA vez, antes de tocar cualquier jsonl.

cleanupPeriodDays no se toca. Antes de cualquier decision sobre jsonl se exige el export local,
la comprobacion contra ese registro y una prueba de resume desechable una sola vez.

Frase literal de la clausula: P5, sesiones (TEXTO LITERAL OBLIGATORIO, N3). El diseno declara: (1) cleanupPeriodDays NO se toca, porque la junction .claude-alvarovans/projects hace que el ajuste afecte a las DOS cuentas (A1, verificado 4 de 4); (2) excluidas SIEMPRE de toda retirada: la terna visible de 3 coordinadoras, las sesiones vivas, el jsonl de la coordinadora vigente (lo lee ctx_acumulado.py) y cualquier jsonl que respalde un GO u orden del usuario no registrada; (3) EXPORT previo de los mensajes del usuario a un registro local OBLIGATORIO antes de tocar cualquier jsonl; (4) como se detecta un GO u orden no registrada: comprobando cada jsonl candidata contra el registro local de mensajes del usuario (el export del punto 3); un jsonl cuyo contenido respalde un GO u orden que no este en el registro queda excluido; (5) prueba de resume con un hilo desechable, UNA vez, antes de tocar cualquier jsonl.

### m-09 Raiz del archivo

La raiz del archivo es un parametro obligatorio sin valor por defecto y permanece como decision
pendiente del usuario. El destino primario recomendado es D:/flight_archive [externa], con fallo cerrado si
D: no esta montado y hash tras escribir. La replica Internxt es opcional y solo contiene zip y
manifiesto de documentacion; jsonl y mensajes requieren escaneo de secretos y autorizacion por
categoria. Una copia local verificada por hash no equivale a subida confirmada, que no es
verificable por script sin comprobacion reproducible del cliente.

Frase literal de la clausula: Raiz del archivo: parametro obligatorio sin valor por defecto (ADENDA 18:30 del usuario). El diseno declara la raiz donde se guardan los veredictos archivados de P2 (y, en la hija de 158c, el zip) como PARAMETRO OBLIGATORIO SIN VALOR POR DEFECTO, DECISION PENDIENTE DEL USUARIO, con: (1) destino primario recomendado D:/flight_archive (disco USB distinto de C:, con FALLO CERRADO si D: no esta montado -- nunca caer a C:-- y verificacion de hash tras escribir); (2) replica OPCIONAL en la carpeta sincronizada de Internxt (cliente 2.6.12 instalado y en marcha; carpeta sincronizada C:/Users/fdl/InternxtDrive, p. ej. C:/Users/fdl/InternxtDrive/vuelo_24h/<fecha>), SOLO para el zip y el manifiesto de la DOCUMENTACION del vuelo -- es el precedente existente C:/Users/fdl/InternxtDrive/vuelo_24h/20261106-1430 (verificado solo lectura por TR-29: directorio_vuelo.zip 3,1 MB, manifiesto_directorio_vuelo.json 110 KB y dos bundles git de 52,4 y 43,8 MB); (3) lo que contenga mensajes del usuario o transcripciones de sesiones (jsonl) NO sale a la nube sin escaneo previo de secretos Y autorizacion expresa del usuario POR CATEGORIA; (4) escribir en la carpeta sincronizada NO prueba que se haya subido: el diseno distingue COPIA LOCAL VERIFICADA POR HASH (comprobable) de SUBIDA CONFIRMADA, y la confirmacion de subida se declara NO VERIFICABLE por script mientras no exista una comprobacion reproducible del cliente (no se inventa ninguna). [externa]

- scripts/archive_arranques.py L16-17: SE MUEVE, JAMAS SE BORRA; L50 mueve solo ARCHIVABLE, salvo --dry-run.

### m-10 CICLO DE VIDA por familia

La tabla aplica USO -> ARCHIVADO -> ELIMINACION a ocho familias, con herramienta existente o
explicitamente por crear. Una familia sin las tres fases y herramienta no se archiva. Cada
transicion usa dry-run por defecto, lista con hash, rc por modo y fila de indice; nada sale del
archivo fuera de P7. La regla de reutilizacion se refleja en estas herramientas y limites:

| Familia | USO | ARCHIVADO | ELIMINACION | Herramienta |
|---|---|---|---|---|
| Documentacion del vuelo | local mientras es citada | copia nocturna en D: (m-13) | por rotacion, 7 diarias y 4 semanales | `nightly_copy.py` y `rotate_archive.py` |
| Salidas raw y grep_hits | 14 dias | compresion a 14 dias inactivos | lista P7 tras copia verificada; archivo propuesto 90 dias | por crear o ampliar rotate_kilo_logs |
| Clones y sandboxes | ronda viva | veredicto, ficheros y manifiesto | TTL 7 dias via P7; SAFE via prune_git_recoverable | P7 + prune_git_recoverable |
| Sesiones de Claude | 14 dias; cleanupPeriodDays NO se toca | zip o compresion local; nube solo con escaneo de secretos y autorizacion por categoria | tras archivo y export, via P7 | por crear, hija P5 |
| Logs de Kilo | 7 dias | comprimido | 30 dias | rotate_kilo_logs.py |
| Reviews, packets, backups y notificaciones | ultimos 20, 20, 10 y 20 | n/a de conteo | resto | prune_runtime_retention.py |
| Scratch del harness | 3 dias | n/a | despues | prune_session_scratch.py |
| Bases vivas | siempre | n/a | no poda manual; VACUUM INTO pendiente | fuera de alcance |

Excepcion: para las clases de la tabla de m-13, y solo para ellas, manda m-13: lo caducado se borra sin lista aprobada y con registro.

Las copias de trabajo no son una familia de esta tabla: nunca se hacen dentro del arbol de una sesion; donde van lo dice WOT-2026-480f.

- prune_git_recoverable.py es un paso MATERIAL dentro del contrato P7: solo tras archivo y hash verificados y con lista aprobada por el usuario con hash; no es una via de eliminacion paralela a P7.

- Este diseno NO modifica ni autoriza el comportamiento propio de rotate_kilo_logs.py, prune_runtime_retention.py y prune_session_scratch.py (cada uno conserva su contrato actual de dry-run, retencion y locks); si se amplia su alcance a superficies archivadas o a nuevas familias, esa retirada pasa por P7 con lista aprobada con hash; si esas rotaciones automaticas deben quedar tambien bajo P7 es una DECISION DEL USUARIO (punto 7 de decisiones pendientes).

Frase literal de la clausula: CICLO DE VIDA por familia (SEGUNDA ADENDA 18:42). El diseno declara la tabla de familias con las tres fases USO -> ARCHIVADO -> ELIMINACION y la herramienta de cada una (seccion 10 de esta ficha): una familia SIN las tres fases y SIN herramienta que las ejecute NO se archiva a ningun sitio; cada transicion la ejecuta un script con dry-run por defecto, lista con hash y rc por modo (patron de la casa) y deja fila de indice; nada sale del archivo sin pasar por el contrato P7; se REUTILIZA lo que existe (archive_arranques.py L16-17, purge_arranques_archive.py L62, rotate_kilo_logs.py L48-49, prune_runtime_retention.py L78-81, prune_git_recoverable.py L4-5, prune_session_scratch.py L44) y solo se escribe codigo nuevo para familias sin sistema.

- scripts/archive_arranques.py L16-17 (SE MUEVE, JAMAS SE BORRA), L50 (mueve solo ARCHIVABLE, salvo --dry-run).
- scripts/purge_arranques_archive.py L15 (PURGADO <fecha>), L62 (TTL_DAYS = 90).
- scripts/rotate_kilo_logs.py L48 (KILO_LOG_COMPRESS_DAYS=7), L49 (KILO_LOG_DELETE_DAYS=30).
- scripts/rotate_kilo_logs.py L10-11: locks y excepcion de vuelo activo.
- scripts/prune_runtime_retention.py L36-40 (exige --dry-run o --apply; nunca borra sin --apply), L78-81 (keep 20/20/10/20).
- scripts/prune_git_recoverable.py L4-5 (SAFE vs RISKY), L19-20 (sin --confirm-risky borra SOLO SAFE).
- scripts/prune_session_scratch.py (--dry-run es el defecto; DEFAULT_DAYS=3).

### m-11 LIMITES del archivo (L-1 a L-8)

Los ocho limites son propuestas pendientes, no autorizaciones: L-1 presupuesto de 20 GB en
Internxt, 100 GB en D: y 5 GB por vuelo (doc de ciclo: L-2); L-2 INDEX.md e indice JSON obligatorios, huerfano en
rojo (doc de ciclo: L-3); L-3 caducidad mediante propuesta P7 con hash (doc de ciclo: L-3); L-4 solo comprimido con manifiesto y hash;
L-5 categorias con autorizacion expresa; L-6 comprobador solo lectura con rc cableado a
flight_stall_check o latido; L-7 fallo cerrado sin caida a C:; L-8 subida distinta de copia.

Frase literal de la clausula: LIMITES del archivo (L-1 a L-8). El diseno declara los ocho limites L-1 a L-8 de la seccion 10: presupuesto con topes (PROPUESTA: 20 GB Internxt, 100 GB en D:, 5 GB por vuelo), indice obligatorio con huerfano=rojo, caducidad con propuesta P7 con hash, solo comprimido con manifiesto y hash, categorias con autorizacion expresa, comprobador de solo lectura con rc cableado a flight_stall_check o latido, fallo cerrado sin caida a C:, y subida distinta de copia.

Excepcion: para las clases de la tabla de m-13, y solo para ellas, manda m-13: lo caducado se borra sin lista aprobada y con registro.

Remision canonica: los nombres y numeros unicos de los limites ratificados viven en `docs/protocol/ciclo_vida_artefactos_vuelo.md`, seccion "Limites unicos L-1 a L-8": la raiz corresponde a L-1; `L1.topes` corresponde a L-2; `L2.indice`, `L2.huerfano` y `L3.caducado` corresponden a L-3; `L4.solo_comprimido` a L-4; `L5.categorias` a L-5; `L6.comprobador` y `L6.cableado` a L-6; `L7.fallo_cerrado` a L-7; y `L8.subida` a L-8. Esta remision no edita las anclas; el estado RATIFICADO del ciclo es el que rige.

### m-12 Documentacion para un agente frio

La documentacion fria debe enlazar el ciclo de vida, una fila nueva del pilar y un INDEX.md en
cada raiz, explicando estructura, indice maquina, recuperacion y contacto.

Frase literal de la clausula: Documentacion para un agente frio. El diseno ordena escribir docs/protocol/ciclo_vida_artefactos_vuelo.md, una fila nueva en vuelo_pilares.md y un INDEX.md en la raiz de cada destino de archivo (Internxt y D:) con estructura, indice maquina, como recuperar una entrada y a quien preguntar.

- Docs existentes: docs/protocol/ciclo_vida_artefactos_vuelo.md, docs/protocol/sistema_agnostico_celdas_y_lentes.md.
- .agent/rules/common/vuelo_pilares.md filas P30..P37 en L34-41.

### m-13 Lo que se guarda en D: rota solo

La tabla de rotacion es la de la seccion 2 de la ficha WOT-2026-480p. La fuente viva es
`.agent/config/archive_rotation.json`: cambiar un plazo es cambiar una linea.

| clase | carpeta | conserva | tope |
|---|---|---|---|
| copia nocturna | `copias` | 7 diarias y 4 semanales | 25 GB |
| base de opencode | `opencode` | 30 dias | 25 GB |
| carpetas de trabajo retiradas | `worktrees` y tandas cerradas | 90 dias | 10 GB |
| borradores y rescates | `borradores` | 30 dias | 2 GB |
| puntos de control de T3 | `puntos_t3` | 30 dias | 5 GB |

Para estas clases y solo para ellas, lo caducado en D: se borra sin lista aprobada, con registro y por
la decision del usuario `57f11467-9bec-4912-ab84-09a9e233d565`. Solo lo hace
`rotate_archive.py`; lo que no esta en la tabla no se escribe en D:.

- La edad sale del nombre que puso quien lo escribio o, en las tandas cerradas, de la tabla. La fecha del disco solo sirve para no borrar.
- Antes de borrar, lo caducado se aparta con el nombre `<nombre>.borrando`: nadie lo toma por una copia.
- Una pasada cortada deja `<nombre>.borrando`; la siguiente la termina. Un `.borrando` cuyo nombre no es de la clase no se toca.
- Las copias no se borran si la ultima buena tiene mas de 36 horas o no coincide con su sello. Una copia mala, o con un enlace dentro, no cuenta; no se borra y se nombra.
- Las carpetas retiradas solo se borran si su ultima fila del indice es `RETIRADO` o `RESTAURADO`. Las tandas cerradas no se borran si tienen algo mas de un mes mas nuevo que su fecha.
- Lo que no esta en la tabla, y lo caducado que lleva un enlace dentro, se queda y se nombra. Los enlaces no se siguen.
- Pasar del tope avisa. No se borra nada sin caducar para hacer sitio.
- Una caducada que falla se nombra y no para a las demas de su clase.
- Una fecha futura no borra nada de esa clase, salvo lo que ya estaba en `.borrando`, y devuelve rc 1. Un indice ilegible deja intacta la clase entera, tambien con rc 1.
- A una unidad de solo lectura ya apartada se le quita el atributo y se reintenta una vez; nunca se hace sobre un enlace.
- Rc 0 tambien significa que le ha tocado esperar: `aplicado` es falso y la pasada no cuenta como hecha. Esperan `PARAR` en `D:/flight_archive` (no el de `worktrees`, vale 24 horas), una suite en marcha o una entrega `en_puerta`. Si otro programa tiene cogido `D:/flight_archive/.p7.lock`, rc 4.
- Sin `--apply` no se escribe ni se borra nada. El aviso del tick rige desde el 12 de enero de 2027.
- La clase `worktrees` se trata con el cerrojo de la retirada (`worktrees/.p7.lock`) cogido, y se suelta al acabarla. Si lo tiene la retirada, la rotacion espera, como con `PARAR`; si lo tiene la rotacion, la retirada acaba con rc 1 sin tocar nada y vuelve a la hora siguiente.
- Lo borrado no vuelve.

El registro queda en `purgas.jsonl` (ultimas 20.000 lineas) y `rotacion.jsonl` (ultimas 400).
Rc 0 indica una pasada buena o una espera, rc 1 un aviso, rc 2 una tabla u orden mal y rc 4
disco ausente o cerrojo ajeno. El indice no se toca.

Orden versionada de la tarea, sin consola intermedia ni variables de entorno:

```text
-X utf8 "<repo_motor>\scripts\flight\rotate_archive.py" --archive-root "D:\flight_archive" --flights-root "<repo_destino>\.agent\runtime\flight" --apply
```

**Copia nocturna**

- Lleva dos bundles y un zip de los papeles del vuelo. Cada copia vale sola.
- `LISTA.json` esta dentro de `papeles.zip`.
- Lo que queda fuera se ve en `LISTA.json`, con su ruta y su motivo. Al recuperar tambien se dice.
- Un bundle se rehace y el zip se relee antes de darle nombre. Sin eso no hay copia.
- No borra copias: solo quita el `.tmp` de una noche cortada.
- Hace una copia al dia. Hace otra si la de hoy se ha danado.
- Espera ante `PARAR`, una puerta o una suite. Esperar da rc 0, `aplicado` falso y no cuenta como hecha.
- Si otro programa tiene el cerrojo, da rc 1.
- Rc 0 es buena o espera, rc 1 es copia mala o cerrojo ajeno, rc 2 es orden mala y rc 4 es disco o sitio.
- Necesita 20 GB libres y nunca usa C:.
- `copias.jsonl` conserva 400 lineas. El tick avisa a las 48 horas desde el 12 de enero de 2027.
- Se puede perder un dia. Se pueden perder dos si una noche no hay copia.
- No van lo que esta en `git stash`, los commits sueltos de otras carpetas de trabajo ni los cambios sin commit.
- Tampoco van los puntos de control de T3, ni siquiera los que el limpiador conserva porque su contenido solo esta ahi.
- Las claves se buscan por formas conocidas. Una clave sin forma reconocible entraria.
- Un `.tmp` que no es suyo, o que lleva un enlace, se queda y se nombra.
- Para elegir otra noche, usa `--copia <UTC>`.
- Sin el programa valen `git clone motor.bundle` y abrir el zip.

**Base de opencode**

- Cada semana, si la conversacion mas vieja tiene siete dias; la tarea corre cada 10 minutos porque los huecos sin lentes, suites ni puertas son cortos (del 28 al 30 de diciembre: el 4,5 % del tiempo).
- Espera ante `PARAR`, una suite, una puerta, un turno vivo de opencode en T3, una conversacion reciente o una base abierta. Esperar no es una pasada buena: deja `aplicado` falso, aunque el rc sea 0.
- Antes de copiar vacia las cinco tablas de claves (`credential`, `account`, `account_state`, `control_account` y `session_share`) y compacta la base. Por eso la copia no es byte a byte la base que habia, pero si es identica a la base de C: que se borra despues.
- Relee la copia completa y la de C: antes de borrar C:. Una pasada cortada se termina en la siguiente; solo se quita la base vieja cuando la huella y los bytes coinciden.
- A las 48 horas sin una pasada buena, el tick avisa.
- `opencode.jsonl` guarda las ultimas 2.000 lineas, unos 14 dias. Rc 0 es pasada buena o espera, rc 1 es copia ilegible o distinta y rc 4 es disco, sitio o T3 que no se puede leer.
- La copia grande `20261230` no cuenta para los topes, lleva dentro tres credenciales y se va el 29 de enero.
- Si falta la base, el tick dice `base ausente` y el gasto queda sin medir hasta que opencode la cree: es nivel AVISO.
- Entre el cambio y la primera lente siguiente no hay base: el historico en C: va de 0 a 7 dias. Un hilo abierto antes del cambio no sigue su conversacion. El gasto anterior al 30-dic no esta en `gasto_anterior.db`.
- Marchas atras: para leer una conversacion vieja se copia a otra carpeta y se abre opencode con `XDG_DATA_HOME`; para volver a la base vieja se aparta la nueva, se pone la de D: en su sitio y se aparta `gasto_anterior.db`.

Orden versionada de la rotacion de opencode:

```text
-X utf8 "<repo_motor>\scripts\flight\rotate_opencode.py" --archive-root "D:\flight_archive" --flights-root "<repo_destino>\.agent\runtime\flight" --apply
```

Orden de copia:

```text
-X utf8 "<repo_motor>\scripts\flight\nightly_copy.py" --archive-root "D:\flight_archive" --flights-root "<repo_destino>\.agent\runtime\flight" --repo "motor=<repo_principal>" --repo "destino=<repo_destino>" --apply
```

Orden para recuperar papeles:

```text
-X utf8 "<repo_motor>\scripts\flight\nightly_copy.py" --archive-root "D:\flight_archive" --restaura "<ruta dentro de flight>" --a "<carpeta nueva>"
```

Orden para rehacer un repositorio:

```text
-X utf8 "<repo_motor>\scripts\flight\nightly_copy.py" --archive-root "D:\flight_archive" --rehace motor --a "<carpeta nueva>"
```

### d-01 REGISTRO diario de espacio libre

El registro vivo es C:/Users/fdl/flight_coordination/disk_free_log.csv [externa] con columnas ts_local,
free_gb, used_gb, total_gb y by. El dueno de la automatizacion queda pendiente del usuario;
la linea base de 14 registros solo informa tasas de crecimiento y nunca convierte una medicion
en una lista aprobada.

Frase literal de la clausula: REGISTRO diario de espacio libre (medicion viva). El diseno nombra el fichero C:/Users/fdl/flight_coordination/disk_free_log.csv (columnas ts_local, free_gb, used_gb, total_gb, by; iniciado el 2026-11-09 17:25 por CO-62) como registro de linea base; propone como DUENO de la automatizacion diaria (P26) a la coordinadora vigente del vuelo dentro de su latido diario, PENDIENTE de decision del usuario; y aclara que la linea base de 14 registros SOLO condiciona decisiones por tasa de crecimiento, NUNCA las retiradas por lista aprobada (N6/E8/O6). [externa]


## Retirada sin archivo de copias derivadas de una base viva

La clase ratificada D-A (messageId `8fd1e710-f365-4fc7-8479-0944d869c5cd`)
permite retirar una copia derivada únicamente cuando cada entrada de la lista
aprobada declara su procedencia absoluta y el ticket o ronda que la produjo.
El modo de aplicación es `--apply-retire-sin-archivo` junto con
`--clase copia_derivada_base_viva`; el modo sin flag de aplicación es dry-run
por defecto y valida y lista toda la lista sin borrar ni escribir una fila.
Antes del primer borrado se revalidan hash de lista, tamaño, mtime, hash,
procedencia, ticket o ronda y ausencia de manejadores abiertos para todas las
entradas. Los ficheros versionados se registran como `SALTADA_VERSIONADA`.
Un origen fuera de git cuenta como cero ficheros versionados únicamente cuando git emite el diagnóstico completo `not a git repository (or any of the parent directories)` y no existe ninguna entrada `.git` en el origen ni en sus padres dentro del horizonte de descubrimiento de Git. Un `.git` presente pero no reconocido aborta la operación (fail-closed), al igual que cualquier otro fallo de git. El dry-run ejecuta las mismas precondiciones que el apply.
La aplicación escribe una única fila `RETIRADO_SIN_ARCHIVO` en el índice de la
raíz montada, con los datos de cada entrada, sin copiar contenido a un zip ni
a un manifiesto.

## Decisiones pendientes del usuario

1. Raiz del archivo y sus condiciones para D:, Internxt, jsonl, mensajes, hash y subida confirmada.
2. Aprobar o aplazar d-03 VACUUM INTO de kilo.db con la precondicion de >= 29,32 GB libres.
3. Reabrir U-R2 para d-02, la compresion NTFS.
4. Dueno de la automatizacion diaria de disk_free_log.csv.
5. Forma exacta de partir la herramienta dentro de 161j o en la hija H1: la decision de partir (161j diseno breve + H1 hija) ya esta tomada por el usuario; se lista por figurar en la seccion 12 de la ficha.
6. Topes del archivo y caducidad propuesta para las raices nuevas.
7. Alcance de P7 frente a las rotaciones automaticas ya existentes (rotate_kilo_logs, prune_runtime_retention, prune_session_scratch): mantienen su contrato propio (propuesta de este diseno) o pasan tambien por P7 con lista aprobada con hash.
