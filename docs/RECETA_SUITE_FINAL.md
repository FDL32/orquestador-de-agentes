# Receta de la suite final

El árbol de entrega del motor debe ser un worktree detached, con ruta corta,
limpio y situado en el SHA que se va a entregar.
Ese es el árbol que comprueba el preflight de `close_pipeline run`.
Si no cumple, aborta con `PREFLIGHT: <causa>`, rc 2 y sin crear estado.
El límite de la ruta lo fija `_ps0a_observation`.

En ese árbol debe existir `.agent/collaboration/TURN.md` con esta fila:

`| **ROL** | **MANAGER** |`

La suite canónica se lanza en ESE árbol de entrega.
El SHA del sello debe ser el SHA que se entrega.

El histórico `RECETA_SUITE_FINAL_20261118.md` del repo_destino,
en la carpeta de diseño del vuelo-20261026b, queda sustituido por este documento.

La congelación, los límites y las frases canónicas se consultan en
`.agent/rules/common/flight_push_policy.md`; este documento no los repite.

## Si aparece una fuente ilegible

Ante `PS6b FAIL ...: fuente ilegible: <árbol> (<fichero>)`, si es
`run_history.jsonl`, mira primero sus filas legibles y comprueba si hay un rojo
del SHA actual. Después aparta el fichero con otro nombre, sin borrarlo, y
anótalo en el diario del vuelo. Repite PS: sin el fichero, el árbol se salta y
se cuenta.

Si las filas legibles contienen un rojo del SHA actual, apartar no basta:
después hace falta una suite canónica verde de ese SHA en ese árbol, o un commit
nuevo. Si es la única fuente, tampoco basta el commit nuevo: hace falta después
una suite canónica en ese árbol, que crea un historial limpio.
Otra salida es retirar el árbol si no es la única fuente y no guarda ese rojo.

Si el sello `last-run.json` está dañado, lo reescribe la siguiente corrida en ese árbol.
Un ilegible pasajero mientras el runner escribía se arregla repitiendo PS.
