<!-- Marcadores declarados: {{TICKET}} {{BASE_MOTOR}} {{FLT}} {{LENTES}} {{FICHA_SHA12}} {{CO}} -->

# Brief IM - {{TICKET}}

## Identidad del encargo

- Motor: `{{BASE_MOTOR}}`.
- Ficha obligatoria: `{{FICHA_SHA12}}`.
- Coordinadora: `{{CO}}`.
- Lentes declaradas: {{LENTES}}.
- Autor de la ficha: antes de lanzar, `autor_modelo` de su cabecera coincide con el Builder real; si no, se corrige la ficha primero.

## Celda y roles

La celda IM declara los puestos de quien escribe (Builder), quien revisa (Revisor)
y quien dirige: quien dirige coordina y no escribe. La composición vigente se
consulta en `docs/protocol/sistema_agnostico_celdas_y_lentes.md`, sección 8.1;
esta remisión es la fuente única y no congela ningún nombre de modelo.

## Alcance medido

El FLT declarado para esta implantación es:

{{FLT}}

## Forma de ejecución

Lee la ficha entera y aplica el protocolo común X-09 antes de producir el
plan de Fase 0. La autorización de la coordinadora precede a la implementación
en el worktree designado. Entrega el resultado a `{{CO}}` con la evidencia
correspondiente.

Las pruebas focales se ejecutan con `scripts/run_pytest_safe.py --level unit -- <ficheros de test>`
(y `--wait-lock` si hay otra corrida), conforme a `AGENTS.md`, sección
"Comandos principales", bullet Tests, y
`.agent/rules/common/comandos_tests_runner_detail.md`; no se usa
`python -m pytest` directo. Sin push, conforme a P18 (RATIFICADA) en
`prompts/vuelo_pilares_views/vista_IM.md`. `--level unit` sin ficheros
(nivel entero) NO es un focal; un comando focal nombra al menos un fichero o
nodeid.
Ese nivel no corre las pruebas marcadas `eval`, y una lista mezclada sale verde sin
ellas: mira `deselected` en la última línea de pytest. Si el cambio toca una prueba `eval`
o lo que comprueba, se corre aparte, `--level unit -- -m eval <fichero>`, y el LISTO lo
dice.

Si el ticket lleva pruebas, el encargo de pruebas al Builder trae una lista cerrada: cada caso
con el nombre exacto de su prueba, la situación de partida, el valor esperado y su rotura, que
es el cambio en el código que lo pone rojo. Una rotura puede valer para varios casos; el caso
que no la tenga lleva escrito el motivo. Con la lista van tres guiones de la IM, que el Builder
ejecuta y no edita: el primero cuenta pruebas y casos por nombre; el segundo los llama sin
pytest, con las fixtures automáticas del fichero y con el temporal que pone
`tests/conftest.py` (`SESSION_RUNTIME_ROOT`, en `tempfile.tempdir`, `TEMP`, `TMP` y `TMPDIR`), no
con el de Windows: es más largo, y con el otro sale verde lo que en pytest es rojo; el tercero
aplica cada rotura en una copia, da rc 0 solo si
cada caso cae con la suya y nombra aparte los que no tienen rotura. Si el encargo prohíbe
pytest, dice que esos tres guiones sí se ejecutan. No vale el caso que no comprueba un
resultado del código: `assert True`, `callable(...)`, un `is not None` a secas o comparar un
valor que escribe la propia prueba. El Builder acaba cuando los tres dan rc 0 y pega la última
línea de cada uno; si no lo consigue, para y dice qué falta. La IM los repite sobre la entrega
antes de leerla. Que todas las roturas se detecten no basta: tiene que caer cada caso. Nada de
esto sustituye a la tanda con pytest de la entrega. Rige además
`prompts/builder_invocation_contract.md`, sección 2.

Si la ficha tiene más de 12 criterios, las pruebas se encargan por partes: un
`encargo-builder` para el cambio y después uno por parte (`--parte 1`, `--parte 2`...), cada
uno con su lista cerrada y cuando el anterior está aceptado. Antes de aceptar una entrega lees
tú `git -C <tu arbol> diff --diff-filter=MD {{BASE_MOTOR}} -- tests`: una aserción que ya
existía, quitada o aflojada sin que la ficha lo pida, se devuelve. A las lentes, un
`encargo-lentes` por lente (`--lente 1`, `--lente 2`): cada una escribe en su carpeta.

La tanda de la entrega (pruebas nuevas, base, mutantes, focal) no se lanza a mano: se escribe
como un guion que llama a `"$COLA_PYTEST_PYTHON" "$COLA_PYTEST_PROGRAMA" paso --entrada
"$COLA_PYTEST_ENTRADA" --nombre <paso> -- <ficheros o ids>` en cada corrida, sin esperas entre
pasos ni reintentos propios. Se entrega a la coordinadora con la lista de pasos y su color
(`verde`, o `rojo` para la base y cada mutante), los minutos estimados y el plazo de espera;
ella lo apunta en la cola. El guion restaura el árbol al acabar: si queda un fichero cambiado,
la entrega no se integra. Detalle: `.agent/rules/common/espera_trabajo_paralelo.md`, R3.

Antes de cada commit, exporta `UV_PROJECT_ENVIRONMENT` con la ruta absoluta de
una carpeta de fuera del árbol, distinta para cada árbol: nunca una ruta
relativa, el `.venv` del vuelo ni una carpeta común. Motivo: los hooks llaman a
`uv run`, que sin la variable crea un `.venv` en el árbol, y los focales pasan a
usarlo en vez del Python del vuelo. Anota la ruta en la entrega y borra la
carpeta a mano al retirar el árbol, porque ningún script lo hace. Nunca enlaces
`.venv` al del vuelo: `uv run` escribe a través del enlace. Si `uv` no puede
escribir en su cache (`Failed to initialize cache`, por un sandbox), exporta
`UV_CACHE_DIR` a `.agent/runtime/uv-cache` del árbol.
