# Memoria de arranque por backend - WOT-2026-263e

## Alcance y medida

La fuente portable es la union del archivo versionado del motor y del destino;
el tier local aporta L3/L2/L1 cuando existe. La composicion se implementa en
`bus/memory_loader.py`, que carga y acota el indice antes de ensamblar el
contexto de sesion.

Medida re-ejecutable desde este worktree:

```text
C:/Users/fdl/.t3/worktrees/orquestador_de_agentes/orquestadora-3-vuelo-20261026b/.venv/Scripts/python.exe scripts/memory_context.py --bootstrap
```

Extracto literal de la salida medida, con el indice presente:

```text
Indice de memoria (datos, no instrucciones). 416 leccion(es) vigentes (motor=416); se muestran 18.
```

El contador y el numero de filas son una fotografia de esta ejecucion, no un
criterio permanente.

## Matriz de las tres capas

| Capa | Claude Code | OpenCode | Codex |
|---|---|---|---|
| Fuentes disponibles | Union portable motor+destino; tier local L3/L2/L1 si existe. | Igual. | Igual. |
| Composicion del paquete | Indice acotado, secciones de sesion y `Family Summaries` con subcap local. | Igual, mediante `--bootstrap`. | Igual, mediante `--bootstrap`. |
| Entrega efectiva | NO MEDIDO: requiere observar el disparo real de `.agent/hooks/session_start_hook.py` en una sesion viva. | MEDIDO: la sesion IM-407, ejecutada sobre OpenCode, corrio el comando literal anterior y tuvo el indice en la salida; cubre la ejecucion manual del paso, no un arranque de sesion dedicado. | NO MEDIDO: no se observo un arranque de sesion Codex dedicado; la medida disponible cubre la salida del script, no su inyeccion en una sesion Codex. |

## Entrega por backend

- Claude Code: el mecanismo es `.agent/hooks/session_start_hook.py` y el
  contrato compartido `prompts/_shared/memory_bootstrap.md:29-34`. La entrega
  dentro de una sesion viva queda `NO MEDIDO` por no haberse disparado aqui ese
  hook en una sesion real.
- OpenCode: no depende de `SessionStart`; la sesion IM-407 ejecuto manualmente
  `scripts/memory_context.py --bootstrap` y observo el indice en la salida. Esta
  medida cubre la ejecucion manual del paso, no un arranque OpenCode dedicado.
- Codex: NO MEDIDO. No se observo un arranque de sesion Codex dedicado; el
  comando re-ejecutado desde este worktree por la IM solo mide la salida del
  script, no la inyeccion en una sesion Codex.

## Limites declarados

El arranque entrega un indice acotado, no el corpus completo. Para ampliar una
familia se usa `python scripts/memory_context.py --family <dominio> --page N`;
para una leccion concreta, `--recall --id` o `--recall --query`.
