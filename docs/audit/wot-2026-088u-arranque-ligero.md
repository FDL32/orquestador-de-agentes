# WOT-2026-088u - Arranque ligero medido por componente

Snapshot fechado: 2026-12-05 UTC. El medidor conserva la tabla por rol y anade categorias medidas en caracteres, convertidas con el factor unico `ceil(chars/4)` como estimacion. `total_tokens` procede del primer usage de Claude, del registro Codex y de `message.tokens` de OpenCode.

## Perfil de lanzamiento por rol

Estadistico: suma sobre la poblacion medida. La fila `resto` usa solo sesiones con al menos una categoria medida; `sin perfil` queda fuera de esa suma.

| Rol | Sistema | Instrucciones | Memoria | Skills | Herramientas | Resto | Cota | Sin perfil |
|---|---:|---:|---:|---:|---:|---:|---|---:|
| CO | 15690 | 43880 | 6682 | 22482 | 16615 | 160257 | COTA_VIOLADA | 895 |
| IM | 13567 | 25379 | 2233 | 7494 | 10648 | 83273 | COTA_VIOLADA | 778 |
| TRclaude | 4437 | 14558 | NO MEDIDO | NO MEDIDO | 9699 | 3309 | cumple | 662 |
| DESCONOCIDO | 8874 | 25862 | NO MEDIDO | NO MEDIDO | 18883 | 17092 | cumple | 3353 |

La cota por sesion medida es `atribuido_sesion >= FRAC_ATRIB_MIN * total_sesion`, con `FRAC_ATRIB_MIN = 0.5`, derivada del fixture sintetico completo: sus cinco categorias convertidas cubren exactamente la mitad del total conocido. Fracciones observadas: CO 0.4183, IM 0.4160, TRclaude 0.8966 y DESCONOCIDO 0.7583. El resto es `total_tokens - suma(convertida)` y puede ser negativo; no se recorta.

COTA NO DETERMINADA en datos reales (estimacion chars/4 no calibrada contra total_tokens real; umbral verificable solo en fixture): CO e IM quedan por debajo de `FRAC_ATRIB_MIN` en esta corrida. La advertencia no maquilla la cifra ni aborta la salida.

Advertencia de muestreo: el perfil procede de 1-4 sesiones por rol (<1 % del total de sesiones); las sesiones sin perfil se informan aparte.

## Evidencia medida

Corrida real en solo lectura con el comando `python scripts/flight/measure_startup_context.py` sobre las cuatro transcripciones Claude mas recientes de proyectos cuyo nombre contiene `orquestador`, las cinco sesiones Codex mas recientes combinando `.codex` y `.codex-gamsgo`, y `opencode.db`. Salida de esta corrida: sha12 `a3b8aee64423`. Solo se conservaron numeros agregados.

## DECISION_HERRAMIENTA_NUEVA

OpenCode no persiste el desglose de arranque en su DB: las tablas `instruction_*` estan vacias y los mensajes system son triviales. Decision: NO se crea herramienta nueva en este ticket y el FLT no la incluye.

## DEPENDE_DE_088S

WOT-2026-088s ya esta integrada en `5fd33515`; este ticket consume esa base y no altera la tabla Puesto/Dirige.
