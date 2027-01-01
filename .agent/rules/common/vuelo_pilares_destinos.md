# Normas de los destinos (parte 2)

Lo que cambia, para el equipo que coordina un `repo_destino`, respecto al índice de pilares del motor (`vuelo_pilares.md`). El motor no usa este fichero: en él solo manda el índice, que no se cambia.

| Parte | Qué contiene | Dónde vive | Manda en |
|---|---|---|---|
| 1. Motor | los pilares | `vuelo_pilares.md` | el motor |
| 2. Todos los destinos | solo lo que se aparta de la 1 | este fichero | cualquier destino |
| 3. Un destino | solo lo que se aparta de la 2 | `<destino>/.agent/rules/normas_vuelo.md` | ese destino |

En un destino manda la 3, después la 2, después la 1. Lo que una no dice se hereda de la siguiente. Una orden del usuario más reciente manda sobre las tres y se escribe en la fila que cambia. Si dos reglas chocan y esto no lo resuelve, se para y se pregunta.

**Formato de las partes 2 y 3.** Una fila por pilar como mucho, con cinco columnas:

- **Efecto:** `CAMBIA`, `NO_APLICA` o `AÑADE`.
- **Qué queda:** lo que se hace en el destino. El texto del pilar no se copia.
- **Huella:** los 12 primeros caracteres del sha256 de la fila entera del pilar, sin espacios en los extremos, el día que se escribió. Si ya no casa, la fila sigue valiendo pero queda «por revisar» y va a la lista de preguntas. Si el pilar se retiró, la fila sobra.
- **Orden:** el messageId del usuario que la respalda; si son varias, la más reciente, y las otras en el texto. Sin orden no hay fila.

Un apartado que acaba en «(vigente)» va entero a las normas vigentes, detrás de los pilares.

## 1. Suelo

Sobre estos pilares solo cabe `AÑADE`, y un `AÑADE` no puede quitar nada. Los cambia únicamente una orden del usuario que los nombre. Hay una sola salvedad, la de P12: la dio el usuario, está entera en su fila de la sección 2, y ni la parte 3 ni un encargo la amplían.

| Suelo | Pilar |
|---|---|
| Nada se borra sin lista exacta, salvo las copias de prueba propias, con las cinco condiciones de la sección 2 | P12 |
| Pruebas completas antes de publicar. El único que admite `CAMBIA`: el destino pone las suyas, no las quita | P17 |
| Push, solo con orden del usuario | P18 |
| Quien hace triaje no programa | P19 |
| Requisito a requisito lo comprueba un revisor, no quien escribe | P28, P29, P30, P35 |
| Dos lentes: ninguna, del mismo modelo que quien escribió o quien revisó; dos del mismo modelo cuentan como una; y una al menos, de un laboratorio distinto al de los dos | P33, P34 |
| El IM y el TR son sesiones de primer nivel; quien programa y las lentes cuelgan de ellos | P10, P30 |
| Los modelos salen del panel, nunca elegidos a mano | P31 |
| A la tercera ronda sin acuerdo se para y se busca la causa | P38 |

Si una norma de la parte 2 o la 3 contradice un pilar sin decirlo y sin citar la orden del usuario, es un error: manda el pilar, se avisa a quien la escribió y se apunta en la bitácora.

También son suelo los secretos, la carpeta `privada/` y los controles de escritura: ninguna fila los toca. Hasta que un programa lo compruebe, cada cambio de la parte 3 lo mira una lente.

## 2. Qué cambia en todos los destinos

| Pilar | Efecto | Qué queda | Huella | Orden |
|---|---|---|---|---|
| P3 | CAMBIA | El IM o el TR pregunta a su coordinadora, nunca al usuario ni a otra sesión; sin respuesta en 30 minutos, a la supervisora del destino, que mira si la activa sigue viva y contesta solo lo que ya digan las normas o la ficha, sin cambiarla ni mandar. La coordinadora decide lo que resuelvan las fuentes de P32. Si le falta contexto, pregunta a la vez a la supervisora del destino y a la antecesora, si la hay; si discrepan, decide la coordinadora. Si la duda es de cómo coordinar, a la supervisora del motor (sección 3). Una consulta por pregunta, y antes se mira si ya está contestada. Cada tramo, 30 minutos desde el envío; al vencer, la coordinadora decide lo que sea reversible: con fecha, forma de deshacerlo y caducidad (si no se dice otra, el fin de la tanda), cinco a la vez como mucho (el sexto es una parada), y si caduca sin el sí del usuario se deshace. No es reversible lo que al deshacerse obligue a borrar algo o a desmontar trabajo apoyado encima. Lo que es suelo lo lleva la coordinadora directo al usuario, sin recorrer la cadena y sin respuesta por defecto; para esto también son suelo las normas propias del destino (la sección 3 de sus normas vigentes), cambiar el DoD o el alcance de una ficha, publicar, añadir dependencias y lo que no se sepa si es reversible. Se apunta y se sigue con lo que no dependa. Los fallos y las mejoras de los programas del motor van a su buzón, con la skill `escalate-to-motor` (orden 3aaf8d29-784a-4692-a548-d221595bb326). | f802638c8bb6 | f627c091-f04c-47d9-a874-764b57a55771 |
| P7 | NO_APLICA | Mover sesiones de cuenta es cosa del motor. Lo que hace un destino ante el cupo, en P41. | 3f2ce3558505 | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P8 | NO_APLICA | No hay triaje obligatorio: se abre un TR cuando hay fichas que preparar. | 8891124e8514 | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P10 | AÑADE | Los topes se cuentan aparte de los del motor: tres coordinadoras sin asentar y dos IM; TR, solo cuando haga falta y nunca más de dos. También aquí el IM y el TR son sesiones de primer nivel, nunca hijas de la coordinadora: los abre ella, con `t3_thread_launch`, en el proyecto de T3 del destino. Nombres CO-<siglas>-n, IM-<siglas>-n y TR-<siglas>-n, con numeración propia (orden cc97c3db-c1fe-4d2c-ac77-5784be5182c8); el título empieza por el nombre. No ocupan plaza en el motor ni van a su registro. | 2878c4e56ce4 | b02c543b-5486-46b1-90aa-27172f496791 |
| P12 | AÑADE | Una salvedad, y solo esta: cada sesión borra al terminar, sin preguntar, las copias de prueba que creó ella misma, si se cumplen las cinco condiciones. 1) La creó esa sesión y puede señalar la orden con que lo hizo; la de un ayudante la borra el ayudante. 2) Está fuera del proyecto, de los árboles de trabajo, del motor, de las copias de seguridad y de cualquier otro repositorio. 3) Es copia de algo que sigue en su sitio, o se vuelve a generar; lo que sirva de prueba ya está guardado con la entrega. 4) Dentro no hay enlaces a otras carpetas; se mira antes, porque el borrado los sigue. 5) Ningún proceso la usa. Se borra por su ruta completa y literal, sin comodines ni variables sin comprobar; se mira que ya no está y se apunta en el informe: ruta, número de ficheros, tamaño y hora. Si falla una condición o hay duda, no se borra: va con su ruta a la lista del cierre de tanda, para un solo sí del usuario. | 0c0956dad6a0 | b65e6570-9341-4610-ae22-dacdac1ca0ff |
| P13 | CAMBIA | Una retro por tanda, no por pipeline, antes de sus pruebas completas y su push: qué ha pasado, con su prueba y su medida, y cinco propuestas como mucho. Una mejora se da por buena cuando se mide en una tanda posterior. La bitácora recoge también los problemas de coordinación, cuando pasan. | 753a4d947ef7 | c58b2523-e2a2-4f5d-9293-e17e60fe2e0a |
| P15 | CAMBIA | El vuelo del destino no es continuo: puede no haber trabajo abierto. Copia de seguridad al cerrar cada tanda y antes de relevar, con la orden que dan sus normas vigentes; si no se puede hacer, se para. | 6439eca2c36c | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P17 | CAMBIA | Las pruebas completas son las del destino, con su orden, sobre el último commit y antes de su push. Entre medias, cada entrega pasa sus pruebas y dos lentes. Antes de lanzarlas se mira si corre la suite del motor, y se espera. | fee71128bd2d | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P21 | CAMBIA | Con una ficha o una tanda abierta: la activa, cada 15 minutos; la supervisora, cada 30. Sin trabajo abierto, ninguno (orden 1c58697a-e0cd-4559-89fe-1b6b6c767365). El de la activa mira también qué consultas han vencido (P3) y relanza los avisos al usuario que sigan abiertos. Si lo único abierto es una pregunta al usuario o algo apartado por suelo, el de la supervisora se para, salvo lo que dice P40 (orden f627c091-f04c-47d9-a874-764b57a55771), y el de la activa va cada 30 minutos como mucho, o en pausa, sin borrarlo. | 9526b8bda75e | 21d81980-6277-4c24-8844-f7ea026928cc |
| P22 | CAMBIA | Cuatro ficheros en la carpeta de vuelo del destino: diario de la coordinadora, equipo, preguntas y bitácora. El diario lleva una línea antes y otra después de cada operación, en su momento y con la hora que da `date`; una empezada y sin resultado se comprueba antes de repetirla. | 73a793a7c376 | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P25 | NO_APLICA | No hay programa de relevo: el relevo es por fichero (P40). | e80460e2724d | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P27 | AÑADE | Vale igual para las normas vigentes y el diario: tras compactar o cambiar de papel se releen enteros. | 1f5bc93843b0 | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P31 | AÑADE | El destino no tiene panel: usa el del motor, y ningún modelo fuera de él, tampoco para una prueba, salvo lo que el usuario ha cambiado para todos los destinos: su coordinadora va con el puesto `co_destino` (orden d3fe8db3-7a1a-44d3-9f0b-1b40b777045a y la de esta fila), y los modelos del panel que él ha retirado de los destinos se cambian por su sustituto (órdenes 45dc71ea-d828-4d96-81f2-275ed3813166 y 37eb7b5c-c4a6-4d6a-955f-3bc6b2f9e286). Cuáles son está en un solo sitio, la tabla `modelos_en_destinos` de `.agent/config/agents.json`, en el motor; aquí no se copia. El modelo y la cuenta de un puesto los da, sin escribir nada, `scripts/flight/resolver_asignacion.py <puesto> --json`, desde la raíz del motor; con una cuenta agotada, `--cuentas-agotadas <cuenta>`. Al modelo que salga se le aplica esa tabla, salvo al de la coordinadora: el de `co_destino` va tal cual, también en un relevo. | 4da0a5437fa2 | 428111a3-791a-4e43-be18-3303e29f514a |
| P32 | CAMBIA | Ante una duda: normas vigentes, configuración y ficha, enteras; pilares y memoria del motor, con ruta y línea; sus documentos; precedente del destino. Lo que se puede medir con una orden, se mide. Si no basta, la cadena de P3; por falta de contexto se pregunta sin agotar antes estas fuentes. | 14fdf0419f7d | f627c091-f04c-47d9-a874-764b57a55771 |
| P37 | CAMBIA | La limpieza automática del vuelo es del motor y no mira la carpeta de vuelo del destino. Allí, diario, bitácora, preguntas y entregas no se borran; entran en la copia de seguridad (P15). Un árbol de trabajo nunca se borra a mano ni con `git worktree remove`: lo retira `scripts/flight/retire_worktree.py`, que guarda copia, y la primera vez en cada destino, con el sí del usuario y un solo árbol. Lo demás, como dice P12. | d76e4a0b181b | b65e6570-9341-4610-ae22-dacdac1ca0ff |
| P40 | CAMBIA | Relevo por fichero y solo por límite de contexto, nunca atado a un ticket; el límite es el del motor y lo mide `scripts/flight/ctx_tick.py` (orden 1c58697a-e0cd-4559-89fe-1b6b6c767365). Lo gestiona la supervisora del destino, nunca la del motor: comprueba la cifra y el traspaso de la saliente; abre a la entrante; comprueba el final (equipo, diario y latidos); si ya son cuatro, asienta a la más antigua, y quedan la activa, la supervisora y la antecesora (en el motor lo hace la entrante, P24); y avisa a la supervisora del motor del cambio de hilo. Cuando la activa se acerca al límite, el latido de la supervisora no se para, o se reanuda. Hay una sola coordinadora activa: la saliente manda hasta que la entrante apunta en el diario «tomo el mando»; después le pasa los mensajes pendientes y queda de supervisora, y la que lo era, de antecesora. Si no hay supervisora o no contesta en 30 minutos, el relevo queda sin resolver: no se lanza nada nuevo y se avisa al usuario (orden f627c091-f04c-47d9-a874-764b57a55771). Sin traspaso, la entrante lo reconstruye como dice su arranque. | bc3c3b2c5930 | 9e0d18cd-f3e8-48f7-b360-2f333fd896cd |
| P41 | CAMBIA | Las cuentas son las del motor, que va primero. Antes de empezar algo nuevo se mira el cupo: con la ventana de 5 horas de la cuenta por encima del 80 %, se usa la candidata siguiente del puesto; si ninguna tiene sitio, no se empieza. Con el trabajo empezado, un error de límite se espera. Lo anterior, orden 1c58697a-e0cd-4559-89fe-1b6b6c767365; lo que sigue, orden 6e951fd7-99c4-4a44-bbf9-f6b03e641539 y la de esta fila, que manda. Para usar un modelo, la orden del usuario se pide solo si es premium: el que lleva `"nivel": "premium"` en `.agent/config/agents.json` del motor. Sin esa orden, un premium no se usa. Abrir un IM o un TR dentro de los topes de P10, con un modelo que no sea premium, no necesita orden del usuario. | 541d93141375 | 423287b7-79ec-4146-a83c-39805c8a42e0 |
| P42 | CAMBIA | Las fichas se admiten con las reglas del backlog del destino, `.agent/collaboration/backlog.md`. | 38ce852f5006 | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |
| P43 | NO_APLICA | El congelado y el push de que habla son los del motor. En un destino el latido se quita cuando no hay trabajo abierto (P21). | d6033f571047 | 1c58697a-e0cd-4559-89fe-1b6b6c767365 |

Cada `CAMBIA` sustituye al pilar entero: se lee solo, sin volver a él. Lo demás se hereda.

## 3. Consultar a la coordinación del motor (vigente)

Órdenes del usuario 5a631e7f-53f7-4328-bdce-613d4d8d5be6 (poder consultar), 3aaf8d29-784a-4692-a548-d221595bb326 (a la supervisora, para no frenar a la coordinadora activa) y f627c091-f04c-47d9-a874-764b57a55771 (es la única puerta). El motor tiene la historia de cómo se ha coordinado: relevos, lentes que fallan, cuentas, cortes, bucles que no convergen.

**Quien pregunta** (coordinadora de un destino), sin pedir permiso y cuanto antes:

1. Busca antes en la memoria del motor, desde su raíz: `python scripts/memory_context.py --recall --query "<tema>"`.
2. Mira quién es ahora, cada vez, porque cambia varias veces al día: `active_roles.supervisor` en el `flight_roster.json` del vuelo del motor. Es la única puerta: a la coordinadora activa del motor no se le escribe. Si no hay supervisora, se apunta y va al usuario. Si no contesta en 30 minutos se mira otra vez: si ha cambiado, se reenvía una sola vez a la nueva; si no, se sigue como dice P3.
3. Envía a ese hilo, con `t3_thread_send`, un mensaje que empieza por `CONSULTA DE CO-<siglas>-n`: qué pasa, qué se ha probado, UNA pregunta y su hilo para contestar. Diez líneas como mucho.
4. Apunta pregunta y respuesta en su diario; si sirve para otra vez, también en la bitácora.

**Quien contesta** (supervisora del motor): corto, con la fuente (ruta o lección de memoria) y al hilo que pregunta. Si no lo sabe, lo dice.

Es un consejo, no una dirección: decide la coordinadora del destino y, en lo que toque al suelo, el usuario. El motor no la coordina, no la registra y no le asigna trabajo.

## 4. Problemas de coordinación en la bitácora (vigente)

Orden del usuario c58b2523-e2a2-4f5d-9293-e17e60fe2e0a. Se apuntan cuando pasan, con una clase:

- `COORDINACION-DESTINO`: ayudantes que no acaban o acaban sin informe, encargos mal entendidos, esperas, relevos, trabajo perdido o hecho dos veces.
- `COORDINACION-MOTOR`: consultas sin respuesta o que no sirvieron, choques de cupo o de pruebas, avisos falsos, normas del motor que estorban o faltan.

Cada una lleva qué pasó y su prueba, tiempo perdido, causa (o sospecha, dicho), arreglo, dueño y si después mejoró. Las del motor se pasan a su supervisora, que las apunta en la bitácora del motor con el mismo número y contesta qué se va a hacer. El análisis de cada tanda tiene un apartado por clase, aunque sea para decir que no hubo nada. Lo que valga para cualquier destino se propone como cambio de este fichero.

## 5. Abrir un destino

1. Una carpeta de vuelo, `<destino>/.agent/runtime/flight/<vuelo>/`, con diario, equipo, preguntas y bitácora.
2. Su parte 3, que puede estar vacía.
3. Las normas vigentes, `NORMAS_VIGENTES.md`, en esa misma carpeta (orden 1c58697a-e0cd-4559-89fe-1b6b6c767365): UN solo fichero con las tres partes ya resueltas, hecho con `prompts/vuelo_pilares_templates/DESTINO_NORMAS_PLANTILLA.md`. No se trabaja con copias: su huella se apunta en el diario y se vuelve a calcular en cada latido.
4. El arranque de su coordinadora, con `DESTINO_ARRANQUE_PLANTILLA.md`; para relevar, `DESTINO_TRASPASO_PLANTILLA.md`.
5. Su línea en la lista de destinos del vuelo del motor, `.agent/config/destinos_con_equipo.json`: la pide a la supervisora del motor.
