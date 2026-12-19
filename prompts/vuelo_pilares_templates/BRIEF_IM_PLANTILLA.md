<!-- Marcadores declarados: {{TICKET}} {{BASE_MOTOR}} {{FLT}} {{LENTES}} {{FICHA_SHA12}} {{CO}} -->

# Brief IM - {{TICKET}}

## Identidad del encargo

- Motor: `{{BASE_MOTOR}}`.
- Ficha obligatoria: `{{FICHA_SHA12}}`.
- Coordinadora: `{{CO}}`.
- Lentes declaradas: {{LENTES}}.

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
