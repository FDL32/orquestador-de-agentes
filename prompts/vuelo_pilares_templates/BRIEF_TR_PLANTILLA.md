<!-- Marcadores declarados: {{VUELO_ID}} {{TR_CODIGO}} {{TR_TITULO}} {{CO_CODIGO}} {{CO_THREAD_ID}} {{MOTOR_ROOT}} {{DESTINO_ROOT}} {{FLIGHT_DIR}} {{PYTHON}} {{FECHA_EMISION}} {{RAMA_TR}} {{BASE_MEDIDA}} {{CORTE_MINUTOS}} {{ID_LIBRE}} {{IDS_OCUPADOS}} {{DATOS_DE_PARTIDA}} {{INSTRUCCION_ENTREGA}} -->

# BRIEF TR-{{TR_CODIGO}} - {{TR_TITULO}}

Plantilla versionada del brief de un TR (celda de triaje). Instanciala
sustituyendo cada marcador por su valor medido en el momento de emitir el
brief; no copies un BASE ni un rango de id de una instancia anterior, porque
ambos caducan en cuanto el motor o el backlog avanzan.

ESTADO: VIGENTE (emitido por {{CO_CODIGO}}, coordinadora, {{FECHA_EMISION}}). Sin lentes sobre este brief.

**Vuelo**: {{VUELO_ID}}. **Codigo**: TR-{{TR_CODIGO}}.
**Reporta a**: {{CO_CODIGO}} (`{{CO_THREAD_ID}}`) por `t3_thread_send`, modo queue; si releva, te avisara la entrante.
Tu threadId lo lees con `t3_thread_configure` sin argumentos. Responde y razona en castellano.
M = {{MOTOR_ROOT}} (motor del vuelo). D = {{DESTINO_ROOT}} (destino). V = {{FLIGHT_DIR}}.
Python: `{{PYTHON}}`.
SIN alta y SIN encolar: las altas SIN encolar las aplica la coordinadora y el usuario decide que se encola.
Protocolo: V/diseno/PROTOCOLO_ROL_OPTIMIZADO_v2_20261204.md; sus bloques van LITERALES abajo.

## Celda y roles

La celda TR declara triador, escritor y revisor. La composición vigente y la
asignación concreta se consultan en
`docs/protocol/sistema_agnostico_celdas_y_lentes.md`, sección 8.1; esta remisión
es la fuente única y no congela ningún nombre de modelo.

CORTE del LISTO: {{CORTE_MINUTOS}} minutos desde tu arranque.
**Worktree**: tu directorio de trabajo (rama `{{RAMA_TR}}`). **BASE**: `{{BASE_MEDIDA}}` (verifica `git rev-parse --short HEAD` antes de escribir, nunca heredes el valor de un brief anterior).
A {{CO_CODIGO}} (o a quien releve) solo le mandas LISTO o BLOQUEO.

## SEGURIDAD (literal en cada encargo a quien escribe, revisor y lentes)

PROHIBIDO ejecutar o escribir `env`, `printenv`, `set`, `Get-ChildItem Env:`, `os.environ` completo o cualquier salida
con valores de variables (solo nombres). No leas `privada/` ni `.env`.
PROHIBIDO pasar `runtimeMode` a `delegate_task`; el material de las lentes va dentro de su worktree.
Nunca instales ni toques ganchos de un repo real. Sin push, sin suite, sin `--level all`, sin
`--no-verify`, nunca `git stash` a secas. Evidencia con `scripts/tools/run_and_exit.py`; nunca `$?` tras una tuberia.
No preguntes al usuario (nunca AskUserQuestion): las decisiones van a {{CO_CODIGO}}.
PROHIBIDO a triador, escritor, revisor y lentes: `agent_controller.py` con cualquier opcion y cualquier guion de cierre, integracion o registro.

## 0. Celda

Composicion vigente (dirige, escribe, revisor de celda, lentes P34, pasada de paquete): no la re-pegues aqui.
Fuente unica: docs/protocol/sistema_agnostico_celdas_y_lentes.md seccion 8.1. Congela el cuerpo antes de lanzar
revisor y lentes. Maximo 2 hijos a la vez; 20 min sin actividad = `task_cancel`.

## 1. Datos de partida (re-medir; no los heredes como hechos)

{{DATOS_DE_PARTIDA}}

## 2. Entrega

{{INSTRUCCION_ENTREGA}}
TU NO editas el destino. No ejecutes pytest. Escribe SOLO bajo la ruta absoluta de tu worktree.

Las pruebas focales, cuando correspondan al puesto escritor/revisor, se ejecutan
con `scripts/run_pytest_safe.py --level unit -- <ficheros de test>` (y `--wait-lock` si hay otra
corrida), conforme a `AGENTS.md`, sección "Comandos principales", bullet Tests,
y `.agent/rules/common/comandos_tests_runner_detail.md`; no se usa
`python -m pytest` directo. Sin push, conforme a P18 (RATIFICADA) en
`prompts/vuelo_pilares_views/vista_TR.md`. `--level unit` sin ficheros
(nivel entero) NO es un focal; un comando focal nombra al menos un fichero o
nodeid.
Ese nivel no corre las pruebas marcadas `eval`, y una lista mezclada sale verde sin
ellas: mira `deselected` en la última línea de pytest. Si el cambio toca una prueba `eval`
o lo que comprueba, se corre aparte, `--level unit -- -m eval <fichero>`, y el LISTO lo
dice.

## Avisos de la coordinadora (fallos de las tandas anteriores)

- El Revisor de la celda se lanza SIEMPRE y revisa fichas antes del LISTO.
- Ningun literal con forma de clave o token en fichas, filas ni LISTO: usa <marcador> mas ruta, linea y sha256.
- IDs nuevos: libres a partir de {{ID_LIBRE}} ({{IDS_OCUPADOS}} ocupados). Re-mide antes de usar uno.
- Cada cifra va con la orden que la midio; sin orden, se escribe NO MEDIDO.
- Textos y guiones se ejecutan en un clon antes de sellar: leerlos no basta.

## 3. Salida

- UNICO sitio donde escribis: `tests/sandbox/tr{{TR_CODIGO}}/` de tu worktree. D, V, M, backlog.md y memoria: SOLO LECTURA.
- Al arrancar toma foto de `git status --porcelain --untracked-files=all` de tu worktree, D y M; repitela al final.
- `LISTO_TR{{TR_CODIGO}}.md`: tabla -> veredicto, sha12 de cada ficha, fila propuesta, veredictos literales con fuente,
  bloque H, decisiones, bloqueos y friccion.

# Protocolo por rol

El protocolo completo (bloques B a H: Comunes, Quien dirige, Quien escribe, Revisor, Lentes, Pasada de paquete,
Medicion) vive en `prompts/vuelo_pilares_templates/MANIFIESTO_ARRANQUE_ROLES.md` bloque G; cópialo LITERAL desde
ahi antes de enviar este brief, no lo redeclares en prosa paralela (gobierno skill/prompt X-09: el prompt-hijo
remite, no redeclara). La tabla de celdas por puesto vive en docs/protocol/sistema_agnostico_celdas_y_lentes.md
seccion 8.1; tampoco la re-pegues aqui, para no congelar un nombre de modelo que luego quede prohibido.
