---
role: orchestrator
cycle_phase: [F1-backlog]
route_kind: entry
---
# Prompt de alta de backlog con recibo
<!-- PROMPT-SUMMARY
what: Alta de un ticket nuevo como fila de backlog.md con recibo mecanico BACKLOG-ADMISSION-RECIBO, emitido por backlog_db_compare.py y contrastado por el guard check_backlog_admission.py, enmienda de una fila viva con backlog_admit_atomic.py --enmendar, o archivo/cierre con --archivar.
when: Tras decidir en el PASO 0 del protocolo de hallazgos que la senal merece una fila NUEVA, antes de commitear el alta. Tambien para corregir, archivar o cerrar una fila que ya esta viva.
not: NO es el triaje pre-pipeline (prompts/backlog_triage.md), NO escala hallazgos del motor al buzon (prompts/escalate_to_motor.md) y NO cubre los otros dos flujos del PASO 0 (prompts/_shared/finding_triage_protocol.md).
-->

contract_id: cid-backlog-admit-v1
Skill canonica: skills/backlog-admit/SKILL.md
source_of_truth: este prompt. La skill `skills/backlog-admit/SKILL.md` es wrapper
operativo; si divergen, prevalece este prompt.

## Convencion de alta corta (WOT-2026-090a)

Esta convencion es forward-only: se aplica a tickets NUEVOS y no reescribe las
filas existentes. La alta atomica escribe tres artefactos relacionados:

1. En `.agent/collaboration/backlog.md`, la fila de `Vista rapida` conserva las
   ocho columnas, pero su `Titulo` es corto y apunta al detalle con los literales
   `Contrato: ticket_contracts.md#<ID> (draft)` y
   `Historial: ticket_history/<ID>.md`. Si existe ficha de triaje, puede anadir
   `Ficha FICHA_<ID>.md`; el DoD y el barrido completo no se duplican en la celda.
2. En `.agent/planning/ticket_contracts.md`, el contrato se inicia como
   `status: draft` con `ticket_id`, `Premise`, `DoD` provisional y `Depende de`.
   El bloque usa una cabecera `## T-<SUFFIX>-001 -- <ID>: <titulo corto>` y el
   campo `**ticket_id:** <ID>` para que los consumidores puedan resolver su
   identidad. `draft` no exige todavia el checklist completo de Contract
   Formation; `review`, `frozen` e `invalidated` mantienen sus reglas vigentes.
3. En `.agent/collaboration/ticket_history/<ID>.md`, se conserva la evidencia
   completa de admision: vecinos barridos, scores, lecturas, descartes y la
   decision. Nada se elimina; solo se mueve fuera de la celda corta.

Usa `scripts/backlog_admit_atomic.py` para escribir los tres destinos como una
transaccion logica. El script valida primero duplicados y literales, y si falla
cualquier escritura restaura byte por byte los destinos originales. La fila
existente sin referencias sigue siendo valida por retrocompatibilidad. El lint
`legacy-format` solo avisa (no cambia el rc) cuando una fila con `Origen` mayor
que `LEGACY_PROSE_CUTOFF_DATE = 2026-12-19` conserva mas de 500 caracteres de
prosa libre tras quitar las referencias `Contrato:` y `Historial:`. Las fechas
iguales o anteriores al corte, y las filas sin fecha ISO, son legadas.

Este prompt documenta el flujo de ALTA de un ticket nuevo al backlog del repo
del alta, incluyendo el recibo que satisface el guard `check_backlog_admission.py`.

**Alcance:** este prompt cubre el ALTA de backlog, la ENMIENDA y el ARCHIVO de una fila viva.
Los otros dos flujos del PASO 0 del `finding_triage_protocol.md` (promocion de
memoria y `preexisting_gate_unblock`) tienen sus propios caminos y NO estan aqui.

## Flujo

1. **Barrido previo** (PASO 0 del protocolo): barre memoria (`archive/observations.*.jsonl`
   de ambos repos), backlog vivo y `_archive/backlog_done.md` con
   `find_similar_signals.py`. Esta herramienta es **generador de senal, nunca
   veredicto**: su salida NO es el recibo de admision. Sirve para identificar
   vecinos potenciales antes de decidir.

2. **Decision de triaje:** clasifica el hallazgo segun la tabla del protocolo.

### Ampliar fila existente vs. ficha hija nueva (medido 2026-10-15)

Cuando el hallazgo nuevo es una ampliacion de un DoD ya existente en una
fila `pending`/`completed-partial`, decide explicitamente entre dos vias
-- nunca en silencio:

- **(a) Ampliar la fila existente** (el patron por defecto hoy): valido
  SOLO si el ticket original todavia NO tiene ningun commit de cierre
  real (ni siquiera parcial). Anadir la ampliacion a una fila sin
  historial de cierre no genera ambiguedad. **Marcador OBLIGATORIO**: la
  ampliacion se antepone en el cuerpo de la fila con uno de los
  marcadores que `backlog_triage.md` reconoce como senal de ampliacion
  (`== AMPLIACION <fecha>`, `== AMPLIADA <fecha>`, `== HALLAZGO NUEVO
  <fecha>`, variantes equivalentes con fecha) -- sin el marcador, un
  triaje futuro no puede distinguir "DoD original con varios sub-puntos
  desde el principio" de "DoD que creció despues de un commit ya
  existente", y esa distincion es la que `backlog_triage.md` exige para
  no aceptar un commit antiguo como cierre total.
- **(b) Ficha hija nueva con `Depende de: <ID padre>`**: OBLIGATORIO,
  no opcional, si el DoD original YA tiene al menos un commit cuyo
  subject empieza literalmente con el ID y que no es trivial (alta de
  ficha, memoria, nota cruzada). Declara en la ficha hija, en su propio
  texto, que parte del DoD original quedo cerrada (con su `commit:<sha>`)
  y cual es la deuda NUEVA -- asi un triaje futuro no tiene que releer
  todo el historial de ampliaciones acumuladas sobre la fila padre para
  saber que esta hecho.

Motivo: una fila que acumula ampliaciones indefinidamente sobre si misma
se vuelve dificil de triar con un solo commit -- cada ampliacion obliga a
releer el cuerpo completo para saber en que capa de DoD esta la fila.
Medido 2026-10-15: filas con 2-3 capas de ampliacion de ~5000-6500
caracteres cada una.

### Enmendar una fila viva (WOT-2026-090y)

Usa este flujo cuando la fila ya existe y hay que corregirla; no copies guiones de otra carpeta. Saca la huella de la linea viva sin su fin de linea y ejecuta:

```bash
python -c "import hashlib,sys; r=[l[:-1] if l[-1:]==b'\r' else l for l in open(sys.argv[1],'rb').read().split(b'\n') if l.split(b'|')[2:3]==[b' '+sys.argv[2].encode()+b' ']]; print(len(r), *[hashlib.sha256(x).hexdigest() for x in r])" \
    .agent/collaboration/backlog.md WOT-2026-XXXXx
python scripts/backlog_admit_atomic.py --enmendar --project-root . \
    --ticket-id WOT-2026-XXXXx \
    --row-file <fila-nueva>.md \
    --ficha-file <carpeta>/FICHA_WOT-2026-XXXXx.md \
    --fila-antes-sha256 <huella> \
    --firma "<sesion>, <fecha>"
git add .agent/collaboration/backlog.md .agent/collaboration/FICHA_WOT-2026-XXXXx.md \
    .agent/collaboration/ticket_history/WOT-2026-XXXXx.md
```

- `--row-file` es una sola linea de ocho columnas con el id en la segunda y
  sin barra escapada.
- `--ficha-file` se llama `FICHA_<ID>.md`, menciona el id, es UTF-8 sin BOM y
  se copia byte a byte.
- `--fila-antes-sha256` es la huella de la linea viva sin su fin de linea; si
  la fila cambio entre tanto, se rechaza.
- `--firma` es una linea con quien y cuando.
- La fila vieja queda en `ticket_history/<ID>.md`.
- rc 1 significa rechazo o fallo, sin cambios en los tres ficheros; rc 2
  significa argumentos mal puestos.
- No hace commit ni toca `ticket_contracts.md`.

### Archivar o cerrar una fila viva (WOT-2026-090z)

Usa `--archivar` para retirar una fila `pending` ya completada o sustituida. Saca
la huella con la orden de la seccion anterior y ejecuta una de estas dos formas:

```bash
python scripts/backlog_admit_atomic.py --archivar --completada --project-root . \
    --ticket-id WOT-2026-XXXXx --fila-antes-sha256 <huella> --firma "<sesion>, <fecha>" \
    --sha <40-hex> --repo-entrega <repo>
python scripts/backlog_admit_atomic.py --archivar --sustituida --project-root . \
    --ticket-id WOT-2026-XXXXx --fila-antes-sha256 <huella> --firma "<sesion>, <fecha>" \
    --texto-file <texto>.md --message-id <uuid>
git add .agent/collaboration/backlog.md .agent/collaboration/_archive/backlog_done.md \
    .agent/collaboration/ticket_history/WOT-2026-XXXXx.md
```

- `--completada` exige `--sha` de 40 hex, alcanzable desde `HEAD` de
  `--repo-entrega`, con asunto `<ID>:` o trailer `Ticket: <ID>`.
- `--sustituida` exige `--texto-file`, una linea sin `|`, y `--message-id`.
- `--fila-antes-sha256` es la huella de la linea viva sin su fin de linea.
- `--firma` es una linea con quien y cuando.
- Rechaza huellas, filas, finales de linea, argumentos, dependencias o
  historiales invalidos.
- Una fila que cite el id con otro texto se enmienda antes con `--enmendar`; la
  orden quita el id exacto de las celdas `Depende de` y nombra las filas
  cambiadas en la salida.
- Las rutas relativas parten de `--project-root`.
- rc 1 es rechazo, tambien por argumentos mal puestos en este modo; si la
  restauracion falla, el mensaje nombra el fichero que difiere.
- No hace commit, no comprueba `origin/main` ni que el `message-id` sea real.

### DoD de mecanismo vs. DoD de medicion (medido 2026-10-15)

Si el DoD de la ficha nueva incluye un sub-punto de medicion temporal o de
ventana (`tasa de bloqueo sobre >=N sesiones`, `before/after de la suite
completa`, `corte por recencia verificado con N candidatas reales`),
separa EXPLICITAMENTE en el cuerpo de la ficha:

- **DoD de mecanismo**: lo implementable y cerrable dentro de una sola
  sesion (el codigo/guard/test que hace la cosa).
- **DoD de medicion**: solo cerrable tras una ventana de observacion real
  (requiere que pase tiempo o que se acumulen datos de produccion).

Sin esta separacion, un ticket cuyo mecanismo ya esta implementado queda
`pending` indefinidamente esperando una ventana de datos que puede tardar
meses, y un triaje futuro no puede distinguir "nada se hizo" de "el
mecanismo esta pero falta medir". Con la separacion, el triaje puede
proponer el mecanismo para archivar y dejar la medicion como deuda
explicita (`deferred` con `Reactivation: condition:<N sesiones
acumuladas>` o equivalente).

3. **Si el resultado es ALTA** (fila nueva en `backlog.md`):
   a. Escribe primero en disco, junto al backlog, la ficha
      `.agent/collaboration/FICHA_<ID>.md` con su contrato conforme; la ficha
      debe existir antes de emitir el recibo. Si la ficha es de `repo_motor` y dispara `PRIMARY_SOURCE_CHECK`, su recibo lleva `revision_motor`: el sha completo (40 caracteres, entre comillas) que da `git rev-parse HEAD` en el arbol del motor donde se midio, y tiene que ser un commit ya integrado en el motor, no el de una entrega pendiente.
   b. Genera despues el recibo con `backlog_db_compare.py --emit-recibo
      --corpus-rev HEAD --out <ruta>` (el recibo mecanico lo emite ESTE
      generador, no `find_similar_signals`). El recibo describe la
      revision padre HEAD en el momento de emision; la fila nueva vive en el
      working tree y se emite inmediatamente antes del commit. Si HEAD avanza
      entre emision y commit, re-emite contra el nuevo HEAD. Para N altas en un
      mismo commit, emite los N recibos contra el mismo HEAD padre antes de
      commitear.
      Comprueba el rc real del comando (por ejemplo, con
      `scripts/tools/run_and_exit.py`) y lee el JSON desde `<ruta>`. El stdout de
      `--emit-recibo` no se captura por `run_and_exit`: su ultima linea es el
      recibo de `exit_code`, no el JSON.
   c. Incluye el recibo en el mensaje del commit del alta, como linea
      `BACKLOG-ADMISSION-RECIBO: <json>`.
   d. Antes de commitear, comprueba la ficha con `python scripts/check_backlog_admission.py --check-ficha <ruta>`; el contrato vive en `.agent/rules/common/backlog_ficha_contract.md`.

4. **El guard contrasta** (fail-closed): si el recibo falta o es incoherente,
   `check_backlog_admission.py` rechaza con `SIN_RECIBO` o
   `RECIBO_INCOHERENTE`.

## Schema del recibo (v1)

Una linea JSON tras el marcador `BACKLOG-ADMISSION-RECIBO:`:

```json
{
  "recibo_version": 1,
  "candidato_id": "WOT-2026-XXXXx",
  "candidato_contenido_sha": "<sha256 de la fila anadida>",
  "corpus": [
    {"path": ".agent/collaboration/backlog.md", "tipo": "backlog", "repo": "alta", "entradas": N},
    {"path": ".agent/collaboration/_archive/backlog_done.md", "tipo": "archive", "repo": "alta", "entradas": M}
  ],
  "corpus_sha": "<sha256 canonico>",
  "entradas_censadas": N,
  "algoritmo": "backlog_db_compare",
  "umbral": 0.12,
  "veredicto_propuesta": {"tipo": "NUEVA", "ids": []},
  "vecinos": [{"id": "WOT-2026-YYYYy", "score": 0.14}],
  "vecinos_barrido": []
}
```

### Campos de vecinos (cambio semantico, WOT-2026-070b)

- **`vecinos`**: candidatos con score >= umbral (0.12). Son los "aceptados" por
  el filtro determinista. Si la lista esta vacia, el alta tiene 0 vecinos
  significativos.
- **`vecinos_barrido`**: top-N candidatos (N=3) cuando `vecinos` esta vacio y
  existen candidatos con score > 0. DISTINGUE "barrido sin coincidencias"
  (vecinos=[] + vecinos_barrido=[...]) de "vecinos aceptados"
  (vecinos=[...] + vecinos_barrido=[]). Si no hay ningun candidato con score > 0,
  ambos estan vacios.

El guard `check_backlog_admission.py` exige `vecinos` NO vacio si
`entradas_censadas >= 2`. El generador satisface esto automaticamente:
cuando el filtro por umbral deja la lista vacia pero existen candidatos con
score > 0, emite los top-N en `vecinos` (con `vecinos_barrido` marcando el
fallback). El guard acepta cualquier score numerico, sin minimo. Solo si NO
existe ningun candidato con score > 0 (corpus totalmente disjunto), ambas
listas quedan vacias y el guard rechaza -- ese es el unico caso residual
donde el autor debe decidir.

## Matriz de DoD para fichas de mecanismo

Toda ficha de ALTA cuyo DoD sea de mecanismo declara, junto al DoD literal,
una Matriz de DoD con una fila por cada clausula del DoD, sin agrupar varias
clausulas en una fila. La tabla tiene exactamente estas seis columnas:
`id | texto literal | comprobacion | ambito | conteo esperado | control positivo`.
Usa el formato, los marcadores y el ejemplo de
`prompts/vuelo_builder_templates/dod_matriz_plantilla.md`.

Para la regla de aceptacion, ver P28 y P29 de
`.agent/rules/common/vuelo_pilares.md`.

Esta exigencia no es retroactiva: aplica desde la integracion de WOT-2026-160i,
sin reabrir ni exigir la matriz a fichas admitidas antes.

## Generacion del recibo

```bash
RECIBO_FILE=<ruta-del-recibo>.json
python scripts/tools/run_and_exit.py --tail 20 -- python scripts/backlog_db_compare.py --emit-recibo \
    --candidato-id WOT-2026-XXXXx \
    --veredicto NUEVA \
    --row-text "| Media | WOT-2026-XXXXx | titulo | ..." \
    --corpus-rev HEAD \
    --backlog .agent/collaboration/backlog.md \
    --archive .agent/collaboration/_archive/backlog_done.md \
    --git-root <repo_del_alta> \
    --out "$RECIBO_FILE"
test "$?" -eq 0
RECIBO=$(tr -d '\r\n' < "$RECIBO_FILE")
```

`--ficha <ruta>` permite indicar otra ficha; una ruta relativa se resuelve
contra `--git-root`. `--sin-ficha-contrato` es una salida de emergencia:
permite emitir el recibo aunque la ficha falte o no cumpla el contrato, deja
una constancia en `stderr` y no añade advertencias al JSON de `stdout`.

El generador importa `derive_corpus_sha` y las constantes del guard
(`DEFAULT_BACKLOG`, `DEFAULT_ARCHIVES`, `ALGORITMO_REQUERIDO`,
`UMBRAL_REQUERIDO`, `RECIBO_MARKER`, `RECIBO_VERSION`) directamente de
`scripts/check_backlog_admission.py`. **Nunca las copia.**

### Contrato de universo del generador

- Universo por defecto = `DEFAULT_BACKLOG` + `DEFAULT_ARCHIVES` (importados del guard).
- Superficies adicionales se anaden.
- Universo RECORTADO: el generador falla explicito y NO emite recibo.
- El recibo emitido declara el universo usado y de donde salio.

## Ejemplo completo

```bash
# 1. Barrido previo
python scripts/find_similar_signals.py --text-file candidato.txt \
    --archive archive/observations.2026-09.jsonl \
    --backlog .agent/collaboration/backlog.md \
    --backlog .agent/collaboration/_archive/backlog_done.md

# 2. Generar recibo
RECIBO_FILE=.agent/collaboration/recibos/WOT-2026-XXXXx.json
python scripts/tools/run_and_exit.py --tail 20 -- python scripts/backlog_db_compare.py --emit-recibo \
    --candidato-id WOT-2026-XXXXx \
    --veredicto NUEVA \
    --row-text "| Media | WOT-2026-XXXXx | titulo | ... |" \
    --corpus-rev HEAD \
    --ficha .agent/collaboration/FICHA_WOT-2026-XXXXx.md \
    --backlog .agent/collaboration/backlog.md \
    --git-root . \
    --out "$RECIBO_FILE"
test "$?" -eq 0
RECIBO=$(tr -d '\r\n' < "$RECIBO_FILE")

# 3. Commit con recibo
git add .agent/collaboration/backlog.md .agent/collaboration/FICHA_WOT-2026-XXXXx.md
git commit -m "WOT-2026-XXXXx: alta de ficha

BACKLOG-ADMISSION-RECIBO: $RECIBO"
```

## Generador: como funciona

El flag `--emit-recibo` en `backlog_db_compare.py`:

1. Carga las universos declarados (backlog, archives).
2. Importa `derive_corpus_sha` del guard para calcular la huella canonica.
3. Valida que el universo declarado cubre al menos `DEFAULT_BACKLOG` +
   `DEFAULT_ARCHIVES`. Si falta alguna superficie obligatoria -> falla y NO
   emite recibo.
4. Determina `FICHA_<ID>.md` (o la ruta de `--ficha`) y comprueba
   automáticamente su contrato antes de construir el corpus. Si la ficha no
   existe o no es conforme, rechaza sin emitir JSON; solo
   `--sin-ficha-contrato` permite continuar con aviso en `stderr`.
5. Emite el JSON del recibo a stdout.

El schema del recibo es EL MISMO que `check_backlog_admission.py` contrasta:
mismos campos, mismas constantes, misma version. El generador y el guard
comparten la fuente (import), no una copia.

## Ensayo de una ORDEN

Antes de entregar una ORDEN, pruebala en un clon del destino. Sus bloques van en un fichero de pasos:

    python scripts/flight/ensayar_orden.py --project-root <destino> --pasos <fichero.sh>

- No se copian guiones de ensayo de otra carpeta: este es el unico.
- Los pasos corren con `bash -eu` dentro del clon. Usan `"$ENSAYO_DESTINO"`, `"$ENSAYO_MOTOR/scripts/..."`, `"$ENSAYO_PYTHON"` y `"$ENSAYO_CARPETA"` (la del fichero de pasos), nunca la ruta real del destino.
- Lo que tiene que fallar se comprueba con `if orden; then exit 1; fi`; `! orden` solo cuenta si es la ultima.
- rc 0, todo bien; rc 1, falla un paso, un control, la config de git o el borrado; rc 2, no se pudo montar y no ha corrido ningun paso.
- No es una jaula: un paso con la ruta real del destino o del motor escribe alli.
