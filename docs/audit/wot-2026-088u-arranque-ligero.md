# WOT-2026-088u - Arranque ligero medido por componente

Snapshot fechado: 2026-12-05 UTC. El medidor conserva la tabla por rol y añade categorias medidas en caracteres, convertidas con el factor unico `ceil(chars/4)` como estimacion. `total_tokens` procede del primer usage de Claude, del registro Codex y de `message.tokens` de OpenCode; el resto es `total_tokens - suma(convertida)` y puede ser negativo.

## Perfil de lanzamiento por rol

La ejecucion sobre las fuentes reales seleccionadas produjo estas cifras agregadas (tokens estimados; sesiones medidas / NO MEDIDO):

| Rol | Sistema | Instrucciones | Memoria | Skills | Herramientas | Sesiones totales |
|---|---:|---:|---:|---:|---:|---:|
| CO | 15004 (4/895) | 43444 (4/895) | 8912 (4/895) | 29976 (4/895) | 9908 (4/895) | 899 |
| IM | 18004 (3/772) | 39889 (3/772) | 2233 (1/774) | 7494 (1/774) | 18767 (3/772) | 775 |
| TRclaude | 4437 (1/662) | 14558 (1/662) | NO MEDIDO (0/663) | NO MEDIDO (0/663) | 9699 (1/662) | 663 |
| DESCONOCIDO | 8874 (2/3350) | 25862 (2/3350) | NO MEDIDO (0/3352) | NO MEDIDO (0/3352) | 18883 (2/3350) | 3352 |

La cota del resto se declara por sesion: diferencia exacta entre el total y la suma de categorias disponibles; no se recorta a cero. Las categorias "instrucciones" y "memoria" siguen la frontera del registro (puede haber memoria dentro de instrucciones o de mensajes developer).

## Evidencia medida

Comando: `scripts/flight/measure_startup_context.py` sobre JSONL Claude reciente asociado al proyecto, JSONL Codex de las dos fuentes locales y la base OpenCode disponible. Solo se conservaron numeros agregados. La tabla por rol mantuvo sus columnas y semantica existentes.

## DECISION_HERRAMIENTA_NUEVA

OpenCode no persiste el desglose de arranque en su DB: las tablas `instruction_*` estan vacias y los mensajes system son triviales. Decision: NO se crea herramienta nueva en este ticket y el FLT no la incluye.

## DEPENDE_DE_088S

WOT-2026-088s ya esta integrada en `5fd33515`; este ticket consume esa base y no altera la tabla Puesto/Dirige.
