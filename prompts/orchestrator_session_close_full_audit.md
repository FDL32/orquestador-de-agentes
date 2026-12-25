---
role: orchestrator
cycle_phase: [F7-cierre-sesion]
route_kind: entry
---
# Prompt: Auditoria Adversarial de Cierre de Sesion
<!-- PROMPT-SUMMARY
what: Auditoria adversarial y cierre canonico de una sesion: encadena tres auditorias de salud y una pasada adversarial sobre el codigo generado y, en modo FINAL con la sesion verde, ejecuta el cierre (Bloque 3: agent_controller.py --session-close, que archiva la colaboracion y muta el estado), escribe los follow-ups en backlog.md (Bloque 5) y propone la memoria.
when: Al cerrar una sesion que toco codigo del motor o del destino: esta auditoria PRECEDE y, con la sesion verde en modo FINAL, el propio prompt invoca el cierre en su Bloque 3 (agent_controller.py --session-close); a mitad de vuelo solo los Bloques 1, 2 y 2.5 (sin 2.5.f ni 2.5.g), nunca los Bloques 3 a 5.
not: NO es el cierre operativo (prompts/orchestrator_session_close_chat.md), NO arranca una sesion (prompts/orchestrator_session_bootstrap.md) y NO corre el Bloque 3 con un ticket IN_PROGRESS.
-->
<!-- auditado 2026-10-07 (WOT-2026-093h): PROMPT-SUMMARY unificado -- what y when describen
     el mismo flujo: la auditoria precede y el Bloque 3 invoca el cierre; se retiro el
     "ANTES de --session-close" de when, que contradecia a what. Revision manual. -->

contract_id: cid-session-close-full-audit-v0
Skill canonica: skills/session-close-full-audit/SKILL.md

## Que es y que NO es

Pasada de auditoria adversarial que precede al cierre canonico de una sesion.
Encadena las tres auditorias estructurales de salud del sistema, anade una
pasada adversarial sobre el CODIGO GENERADO en la sesion (el paso que el flujo
de cierre anterior omitia), y solo entonces deja proceder al cierre operativo y
a la promocion de memoria.

NO reimplementa la logica de las skills que orquesta. Es un wrapper contextual:
- la salud del sistema la posee `skills/system-health-audit/SKILL.md`;
- el cierre operativo lo posee `skills/manager-session-closeout/SKILL.md` +
  `prompts/orchestrator_session_close_chat.md` (comando canonico
  `agent_controller.py --session-close`);
- la promocion de memoria la gobierna `prompts/memory_upload.md`.

El contrato del auditor lo gobierna integramente `prompts/audit_agent_output.md`
(CEM v0, evidencia antes que relato, doble pasada, frontera del auditor); este
prompt NO lo reproduce, solo lo aplica al cierre de sesion. MODO read-only por
defecto: audita y propone el cambio minimo; no parchea salvo instruccion explicita.

### Tres modos: cierre FINAL, cierre FINAL-diferido por causa ajena y mid-flight (WOT-2026-029c)

Este prompt esta escrito para el cierre FINAL de una sesion. Antes de correrlo,
DECIDE en cual de los tres modos estas -- porque el Bloque 3 (cierre canonico) es
DESTRUCTIVO del estado de continuacion y no debe ejecutarse a mitad de vuelo:

- **Cierre FINAL** (modo por defecto de este prompt): la sesion TERMINO, no queda
  ningun ticket `IN_PROGRESS` ni vuelo abierto. Flujo COMPLETO: Bloques 1->2->2.5,
  y luego el Bloque 3 corre `agent_controller.py --session-close` (archiva la
  colaboracion, resetea STATE a IDLE, rota proyecciones) + Bloque 4 (memoria) +
  Bloque 5 (backlog). El humano revisa y pushea. Es el unico modo que ejecuta el
  Bloque 3.

- **Mid-flight** (parada a mitad de vuelo, NO cierre): quieres auditar y dejar un
  handoff en un checkpoint mientras el vuelo/lote SIGUE abierto (hay tickets por
  delante o un ticket `IN_PROGRESS`). Flujo RECORTADO y read-only:
  - Corre los Bloques 1 y 2 (salud + auditoria adversarial de los diffs hasta aqui).
  - Del Bloque 2.5, en mid-flight SOLO sus sub-bloques de LECTURA y PROPUESTA
    (2.5.a-2.5.e leen el manifest y triagean; 2.5.h-2.5.j solo PROPONEN). **NO
    ejecutes 2.5.f ni 2.5.g:** 2.5.f (`add artifact_decision`) ESCRIBE al
    `manifest.jsonl`, y 2.5.g (`archive` + `gc`) MUTA y PURGA sesiones -- `gc`
    borra con `shutil.rmtree` de forma IRREVERSIBLE. Eso materializa/destruye
    estado y contradice la parada read-only; la decision por artefacto (2.5.f) y
    el archive/gc (2.5.g) se DIFIEREN al cierre FINAL. "Informativo" en 2.5
    significa "no bloquea el cierre", NO "no escribe a disco": por eso 2.5.f/2.5.g
    quedan fuera del mid-flight.
  - **NO corras el Bloque 3.** `--session-close` archivaria la colaboracion y
    resetearia STATE -> BORRARIA el estado de continuacion que el vuelo necesita
    para retomarse. Es el error que este modo existe para prevenir.
  - Handoff **SHA-free** (no incrustes el HEAD como estado; ver
    `scripts/check_handoff_state_sha.py` / WOT-2026-024t): el estado se VERIFICA
    contra git al retomar, no se escribe en prosa que caduca.
  - **NO push.** El humano decide cuando publicar; una parada mid-flight es local.
  - Memoria/backlog: difiere la promocion (Bloques 4/5) al cierre FINAL; en mid-flight
    solo se dejan DRAFTs con evidencia (no se materializan tickets ni memoria todavia).
  - Emite un parte de parada (que quedo hecho, que sigue pendiente, punto exacto de
    retomada) en `orchestrator_pipeline/reports/`, NO un cierre.

  Regla dura: si hay un ticket `IN_PROGRESS` o un lote abierto, estas en mid-flight
  por definicion -> Bloques 1/2/2.5 SI, Bloque 3 NO. La seccion "Cuando NO usarlo"
  de abajo (ticket `IN_PROGRESS`) se refiere al Bloque 3, no a la auditoria.

- **Cierre FINAL-diferido por causa ajena**: la sesion TERMINO y no queda trabajo
  propio abierto, pero el Bloque 3 esta bloqueado por un gate en rojo cuya
  propiedad es ajena y cuyo defecto ya esta fichado en OTRO ticket. cita por comando la
  ficha viva del gate ajeno (ruta, id y salida verificable), registra
  esa citacion en el parte de parada y deja constancia de que el Bloque 3 queda
  diferido. Este modo no permite declarar un falso verde ni dejar la sesion abierta indefinidamente:
  la sesion queda cerrada con el diferimiento explicito
  y el seguimiento queda en la ficha ajena.

  `--skip-gates` (WOT-2026-020i) no convierte este modo en un waiver. Degrada los
  fallos bloqueantes de `prepush_check` a `rc=0`, como muestra
  `.agent/agent_controller.py:7364` al reenviar el flag,
  `scripts/session_closeout.py:3309` al pasarlo a prepush y
  `scripts/prepush_check.py:5469` al devolver `0`. Pero NO cubre pasos bloqueantes
  posteriores de `session_closeout` (roster, latido e hilo fallido), ni sustituye
  la cita verificable de una ficha ajena. La ficha viva sigue siendo necesaria;
  un waiver libre no es valido.

Distincion con skills hermanas:
- `system-health-audit` = salud de las 3 capas (es el Bloque 1 de esta pasada).
- `audit-pipeline` = meta-auditoria post-pipeline TRANSVERSAL del backlog completo (TODOS los tickets cerrados, no uno solo).
- `audit_agent_output` = auditoria esceptica generica de output (es la
  herramienta del Bloque 2; aqui se aplica a los diffs de la sesion).
- esta pasada = orquesta las anteriores + cierre + memoria en un cierre de sesion.

---

## Prompt

```text
Auditas el cierre de esta sesion como AUDITOR adversarial, no como narrador.

CONTRATO: rige `prompts/audit_agent_output.md` (CEM v0) en su totalidad; no se reproduce aqui. En una frase operativa: rige `prompts/_shared/evidence_contract.md` (criterio y etiquetas de hallazgo), y responde con conclusiones + evidencia citada, no con volcados de archivos. Para los detalles del contrato (frontera del auditor, verificacion topologica, checklist esceptico, clasificacion CEM) lee el prompt fuente; no los repitas en tu reporte.

REGLA DE PARADA (especifica de esta pasada de cierre): si cualquier gate sale en rojo, o si un hallazgo contradice una afirmacion previa del Builder/Manager, DETENTE. Si es rojo-propio, DETENTE y volver al Builder: no lo conviertas en un diferimiento. Si es rojo-ajeno ya fichado en una ficha viva y verificable, usa el tercer modo, cierre FINAL-diferido por causa ajena, con la cita por comando y el registro en el parte de parada. No avances a la promocion de memoria. Surfacea la contradiccion explicitamente (claim original vs evidencia real) en vez de taparla. La memoria solo se promociona sobre una sesion verde y reconciliada.

Ejecuta en este orden y reporta por bloque:

== BLOQUE 1: AUDITORIA DE SALUD DEL SISTEMA (3 auditorias estructurales) ==
1. `prompts/audit_post_change_system_health.md` (contract_id cid-system-health-audit-v0). Recolector determinista primero: `python scripts/collect_system_health.py --motor-root <repo_motor> --project-root <repo_destino> --mode auto`. El script RECOLECTA (testigo read-only); TU AUDITAS (aplicas juicio). Su Fase 8 (pasada adversarial) invoca `prompts/audit_agent_output.md` sobre la salida del recolector: hazla explicita, no implicita.
2. `prompts/audit_complete_motor_destination.md`. Analisis estrategico read-only de arquitectura/portabilidad/loop Builder-Manager. NO muta el arbol; produce blueprint de tickets para DESPUES, no acciones ahora.
3. `prompts/audit_portability_legacy_surface.md`. Inventario read-only de stubs legacy y candidatos a extraer/retirar; propone follow-ups pequenos.

3.4 CABLEADO DE LOS HOOKS. Los hooks son el fallo mas repetido de este repo: se rompen a menudo y en silencio. Un guard que nadie invoca es una NORMA, no una barrera (WOT-2026-024u).
   REGLA: todos los comandos de 3.4/3.5 se corren con cwd=`<repo_motor>` (el checkout donde se COMMITEA) y con `<repo_motor>\.venv\Scripts\python.exe`. Nunca desde el `principal` (audita codigo stale: da rc=0 sobre codigo viejo) ni con el `python` del PATH. Antes de empezar: `git -C <repo_motor> rev-parse HEAD` == el HEAD que cierras.
   - `<repo_motor>\.venv\Scripts\python.exe scripts/check_guard_wiring.py --project-root <repo_destino>` -> **exit 0 obligatorio**. UNDECLARED o stale BLOQUEAN el cierre (mecanizado: el script devuelve 1).
   - `<repo_motor>\.venv\Scripts\python.exe scripts/check_hook_interpreter.py --hooks-dir "$(git rev-parse --path-format=absolute --git-common-dir)/hooks"`
     **`--hooks-dir` NO es opcional.** El discriminante es el **rc + contexto**, no solo la cadena: tras **WOT-2026-025d** el script devuelve `rc=1` si hay `.pre-commit-config.yaml` PERO ningun hook instalado (el viejo fail-open "salio verde igual" ya esta cerrado). Por tanto `exit 0` con `--hooks-dir` correcto YA es fail-closed. Cuidado con el caso legitimo: `(none present)` con `rc=0` es CORRECTO cuando NO hay `.pre-commit-config.yaml` en absoluto (nada declarado, nada que instalar) -- NO lo trates como rojo. La salida termina en `(pre-commit, pre-push)` cuando hay hooks; CITA ese parentesis como confirmacion informativa, pero el veredicto lo da el rc. Si `--hooks-dir` apunta mal (p.ej. al `.git` del worktree en vez del `common-git-dir`), el check no mira nada -> corrigelo.
     Por que (defecto de produccion ya CERRADO por 025d; esta nota es historica): stage manual deliberado -- un hook automatico seria circular.
   - Los hooks reales viven en `<common-git-dir>/hooks` (el checkout PRINCIPAL), no en el `.git` del worktree.
   - **LIMITE del veredicto (leelo antes de fiarte):** `check_guard_wiring` es fiable en la ruta CONFIG (parseo estructural de `entry:`/`run:`/`command`). Su ruta PYTHON-SINK puede SOBRE-DECLARAR (falso-WIRED). Si un guard sale WIRED y no ves su call-site, VERIFICALO A MANO. Detalle y alcance: docstring del modulo + los casos `should_wire_override` del corpus -> **WOT-2026-025c** (ojo: no todos desaparecen con 025c; el corpus dice cual sobrevive).

3.5 PORTABILIDAD DEL MOTOR (el motor debe ser AGNOSTICO del destino). Regla escrita que el propio motor ha incumplido en lo que distribuye (WOT-2026-024z): una norma no es un mecanismo. Verifica con probes, no leyendo:
   - Ningun fichero de `MANIFEST.distribute` puede hardcodear el nombre/ruta de un workspace, de un destino, NI del propio checkout del motor. Dentro de los prompts la ruta se cita SIEMPRE como `<workspace_activo>` / `<repo_motor>`, resueltos por `AGENT_PROJECT_ROOT` o `motor_destination_link.json` (`runtime/motor_link.py`).
   - Probe (denominador CERRADO y agujas COMPLETAS -- las dos cosas, o no mide la regla):
     - DENOMINADOR: expande cada entrada de `MANIFEST.distribute`; las entradas de DIRECTORIO (hoy `skills/`, +96 ficheros) NO se saltan, se recorren. Filtra por `git ls-files` (solo lo VERSIONADO viaja). Emite el conteo: `N entradas -> M ficheros versionados auditados`. **Un probe que no publica su denominador no cuenta** (es el defecto de 024c: saltar en silencio y decir ERROR=0).
     - AGUJAS (todas, no solo la 1a): nombre del workspace activo, nombre del checkout `_dev`, nombre del `principal`, `C:\Users`/`C:/Users`, y el username del operador. **0 hits obligatorio en TODAS.**
     - **MECANISMO (WOT-2026-024z DoD(d) / 025e, cerrado 2026-07-15):** este probe ya NO se hace a mano. `scripts/check_distribution_agnostic.py` lo implementa (denominador cerrado publicado, agujas workspace/`_dev`/`C:\Users`/username con la allowlist de meta-menciones) y esta CABLEADO en `.pre-commit-config.yaml` (`id: check-distribution-agnostic`). La aguja del checkout `principal` NO se incluye: `orquestador_de_agentes` a secas es el NOMBRE CANONICO del repo (47 usos legitimos medidos), no una fuga. El hardcode que este advisory citaba (`orquestador_de_agentes_dev` en `orchestrator_session_bootstrap.md`) quedo des-hardcodeado por 025e.
   - `motor_destination_link.json` es UNTRACKED, machine-specific y de runtime -- no es un artefacto versionado. **NO lo leas desde `repo_motor`**: puede no existir (worktree de trabajo) o existir STALE (el principal lo tiene de otra epoca, apuntando a si mismo). Leerlo del sitio equivocado no falla: acierta con datos caducados. Resuelve SIEMPRE por `AGENT_PROJECT_ROOT` o por el `--project-root` del cierre; si usas el link, usa el del **workspace activo** y comprueba que su `motor_root` apunta al checkout donde de verdad se commitea.
   - El motor no versiona artefactos de sesion ni output de auditorias (**WOT-2026-024o**, que ABSORBIO a 024y el 2026-07-15: eran el mismo trabajo sobre la misma superficie). Probe: `git ls-files destinos/ .agent/runtime/reviews/ .agent/runtime/audit/` -> **0 lineas**. Trackeado == publicado.
     (WOT-2026-024o cerrado 2026-07-15, commit 2480116: `destinos/pii-path-audit/INVENTARIO_PII_RUTAS.md` -- el unico fichero bajo `destinos/` -- se movio integro al `_archive` del workspace y el directorio se retiro. Este probe ya sale VERDE.)
   - Topologia (corregido 2026-10-21, bucle de gobierno 4 lentes independientes -- la cifra fija
     de abajo quedo obsoleta frente a WOT-2026-104f, norma de aislamiento por worktree adoptada
     2026-10-18): **N worktrees de UN repo (uno por sesion/agent-workspace activo que escribe
     codigo en el motor, regla WOT-2026-104f) + UN repo SEPARADO** (el `<workspace_activo>`). YA
     NO es una cifra fija de "DOS worktrees": medido en vivo con `git worktree list` el
     2026-10-21, 30 entradas en total para el repo motor (incluyendo `<principal>` y el worktree
     legacy `_dev`). Verificalo SIEMPRE con `git worktree list` + `git remote get-url origin`,
     declarando si tu cifra incluye o excluye `<principal>`/`_dev` -- el numero cambia con cada
     sesion que abre o cierra su propio worktree, nunca lo des por una cifra fija ni por la de
     esta nota.
     - `<repo_motor>` (el worktree que estas usando, uno de los N) -> en `main` o tu rama de
       sesion, aqui se commitea. Su `.git` es un FICHERO gitlink.
     - `<principal>` -> worktree de CONSUMO (deberia estar DETACHED; un commit ahi no cuelga de
       ningun branch). Es el checkout que POSEE el `<common-git-dir>`: los hooks de TODOS los
       worktrees viven ahi. Si lo encuentras en una rama real (no detached), es posible senal de
       incumplimiento del invariante de consumo de esta seccion (y de WOT-2026-104f si esa sesion
       esta escribiendo codigo ahi en vez de en su propio worktree) -- reportalo, no lo "arregles"
       tu poniendolo en detached sin mas contexto (podrias pisar trabajo ajeno).
     - `<workspace_activo>` -> **repositorio INDEPENDIENTE** (su propio origin, distinto del
       motor; su propio `.git`, `main` y HEAD). NO comparte common-git-dir: sus hooks son suyos.
       `sync_principal.py` NO lo gobierna.
     El `<principal>` STALE frente a `origin/main` es NORMAL entre syncs: lo sincroniza
     `sync_principal.py`, su primera barrera. Pero OJO: un guard corrido DESDE el principal stale
     audita codigo viejo (ver 3.4).
   - Reporta cada punto como VERIFICADO (con el comando) o NO VERIFICADO. Un hardcode en un fichero que VIAJA es bloqueante: contamina a todos los destinos.

3.6 OPTIMIZACION DE SUITE (opcional, solo si la evidencia lo pide). NO es parte del cierre obligatorio: es una capacidad que el cierre PUEDE disparar cuando la telemetria justifica el gasto.
   - Disparador (MEDIBLE, no "por si acaso"). Umbral CANONICO -- si lo cambias, cambialo AQUI: **duracion de `--level all` > 600 s**. Fuente: el `run_history.jsonl` de la **RAIZ AUDITADA**, `<raiz_auditada>/.agent/runtime/pytest-safe/run_history.jsonl` (que raiz es, como se resuelve y como se declara: el bullet RAIZ RESUELTA de abajo; desde WOT-2026-054f NO se hardcodea `<repo_motor>`), campo `duration_s` de la ultima linea con `"level": "all"`, `"status": "finished"` **y `"args_mode": "default_discovery"`**. Dispara si se cumple CUALQUIERA:
     (a) `duration_s` de esta sesion > 600 s;
     (b) tendencia: la mediana de `duration_s` de las 5 corridas COMPLETAS mas recientes supera en >20% la de las 5 anteriores;
     (c) el mismo `nodeid` aparece en `top_slowest` en >=3 de las 5 ultimas corridas COMPLETAS.
     Los tres se computan del MISMO fichero; CITA el numero que obtuviste.
   - **SOLO CORRIDAS COMPLETAS (WOT-2026-044o).** `level: all` NO basta: una corrida lanzada con filtro (`-k algo`) ejecuta un SUBCONJUNTO y se registra igual con `level: all`. Medido 2026-07-31 sobre 498 corridas reales: `args_mode` separa las poblaciones (`default_discovery` n=304, mediana 4618 passed; `explicit_args` n=25, mediana 1 passed). Tomar "la ultima linea `level: all`" a secas puede caer sobre una corrida filtrada, medir 27 s en vez de 400 s y declarar la suite dentro de presupuesto siendo FALSO -- es el falso verde que este criterio cierra. Si tras filtrar no queda ninguna corrida completa, el disparador es **NO VERIFICABLE**: dilo, no caigas al criterio viejo.
   - **RAIZ RESUELTA OBLIGATORIA (WOT-2026-054f).** El fichero NO es "el del motor": es el de la **raiz auditada**, el repo cuya suite se esta auditando. `run_pytest_safe.py` escribe `run_history.jsonl` bajo el `.agent/runtime/pytest-safe/` de la raiz que resuelve su `--project-root`: motor y cada destino tienen historiales INDEPENDIENTES. Medido 2026-08-10: el MISMO criterio dio 3 resultados distintos en 3 raices (motor `_dev` 500 filas/314 completas; destino `Crear_Texto_LLM` 95/75; workspace del motor 13 filas con `duration_s=null` en 8). El sesgo estaba en este prompt: hardcodeaba `<repo_motor>` y no exigia declarar la raiz usada.
      - SELECCION DE RAIZ: el cierre de un DESTINO (`--project-root <destino>`) computa contra `<destino>/.agent/runtime/pytest-safe/run_history.jsonl` si alli existe, NO contra el del motor; el cierre de la suite propia del motor (dogfooding) computa contra el del motor. NUNCA "la raiz que tengas a mano" -- es la misma regla que 4.0/WOT-2026-089e aplico a la memoria.
      - RECHAZO por formato: toda declaracion del disparador (dispara / no dispara / NO VERIFICABLE) debe incluir la linea literal `RAIZ RESUELTA: <ruta absoluta del run_history.jsonl usado>` + etiqueta de estado + numero de filas leidas. Una declaracion sin esa linea es **RECHAZADA**: quien audita el cierre (MANAGER / pasada adversarial) exige re-computarla antes de aceptarla; no vale citar solo el nombre del fichero. La comprobacion es de FORMATO (presencia del literal y de una ruta absoluta -- mecanica), NO analisis semantico de la prosa, y NO es un gate de codigo en `scripts/prepush_check.py`: validar prosa con codigo falla historicamente (WOT-2026-025c); queda como clausula normativa de este contrato.
      - TRES ESTADOS del probe sobre esa raiz, con etiqueta propia (no se confunden; el motivo de un NO VERIFICABLE es parte de la declaracion):
        (1) `AUSENTE` -- no existe el fichero en la raiz auditada (un destino puede tener solo `last-run.json`): `disparador NO VERIFICABLE: run_history.jsonl AUSENTE en <raiz>`. No lo declares "dentro de presupuesto", y NO lo sustituyas en silencio por el fichero del motor: sus numeros corresponden a otra suite; si lo usas, dejalo explicitamente marcado como REFERENCIA etiquetada, nunca como disparador.
        (2) `PRESENTE-COMPUTABLE` -- hay al menos una fila con `level: all` + `status: finished` + `args_mode: default_discovery` **y** `duration_s` numerico: los criterios (a)-(c) son computables; CITA el numero.
        (3) `PRESENTE-SIN-DURACION` -- el fichero existe y hay filas que pasan el filtro, pero `duration_s` es `null` en TODAS ellas (el escritor registra `null` cuando no pudo medir: filas conciliadas como `aborted` por `dead_pid`, o `finished` sin linea de resumen parseable; medido en el workspace del motor: 8 de 13 filas). `disparador NO VERIFICABLE: duration_s=null en <N> filas coincidentes de <raiz>` -- NO VERIFICABLE por causa DISTINTA de (1) y del caso WOT-2026-044o (filas hay, pero ninguna sobrevive el filtro `default_discovery`). No lo reportes como AUSENTE (la telemetria esta presente pero no es util), y no lo cuelgues por computable.
   - Si dispara: `prompts/suite_optimization.md` (contract_id cid-suite-optimization-v1). Es RECOLECTOR -> JUEZ: lee `run_history.jsonl` + la tabla de durations; NUNCA optimices desde la intuicion ni desde la atribucion de pytest (TRAMPA-1 del prompt: la atribucion MIENTE con teardown session-scoped).
   - Non-goals que el cierre debe hacer respetar: NUNCA mock-drift, NUNCA relajar asserts, NUNCA tocar barreras git reales. Un piloto exige before/after medido y guard; sin las DOS condiciones duras del PASO 2, no se aplica.
   - Si NO dispara: dilo con los NUMEROS reales (`suite <N>s < 600s; tendencia <+X%>; sin nodeid recurrente`), no con la formula vacia. Si no puedes computarlos: `disparador NO VERIFICABLE: <razon>`.

3.7 REGISTRO DE FOLLOW-UPS DEL MOTOR -- va la ULTIMA del Bloque 1 a proposito: recoge los follow-ups que generan 3.4/3.5/3.6. (cierra el agujero: los follow-ups que proponen 1-3 NO pueden quedarse en el chat ni en la memoria de sesion; se persisten como tickets candidatos en el backlog del WORKSPACE de desarrollo del motor para que puedan desarrollarse despues). El motor (`repo_motor`) debe permanecer agnostico/portable: NUNCA se escribe un follow-up en `repo_motor` (ver `prompts/audit_portability_legacy_surface.md`). El destino del registro es el repo_destino del motor = su workspace de dogfooding.
   - **Gate de evidencia (mismo umbral que el Bloque 4 para memoria):** un follow-up SOLO se registra si tiene evidencia verificable (SHA/diff/exit-code/cita de prompt/evento de bus). Sin evidencia -> se descarta o se degrada a observacion; no se infla el backlog con "seria bueno revisar X" especulativo.
   - **Resolucion del workspace (portable, CON MECANISMO -- no basta con prohibir el atajo):** resolver `<destination_root>` en este orden, y CITAR cual gano:
     (1) `AGENT_PROJECT_ROOT` si esta definido y `Test-Path` da true. Medido 2026-07-15: en esta maquina esta VACIO por defecto -- no cuentes con el.
     (2) El `--project-root` con el que YA se invoca `agent_controller.py --session-close` en el Bloque 3: es el mismo `<repo_destino>`. Reutilizalo -- es la fuente que el cierre ya usa y que el operador ya tuvo que dar.
     (3) El `motor_destination_link.json` del workspace de (2), campo `destination_root`, SOLO para verificar coherencia (debe coincidir con (2)).
     (4) Si (1) y (2) fallan: DETENERSE y pedir el workspace. NO adivinar una ruta literal.
     - **NO leas el link desde `repo_motor`** (regla corregida 2026-07-15, medida): el link es UNTRACKED y machine-specific. En `_dev` no existe; en el `principal` existe pero STALE (v9.14.1, de hace seis semanas, con `motor_root` apuntando al propio principal). Leerlo desde `repo_motor` NO falla de forma ruidosa: **acierta con datos caducados**. Detalle de la topologia real en 3.5.
     - Tras resolver, VERIFICA la frescura: `motor_root` del link debe apuntar al checkout donde de verdad se commitea (`_dev`), no al principal. Si apunta a otro sitio, el link esta stale: no lo uses, reporta.
   - **Gate de presencia (barrera, no friccion):** verificar `Test-Path <destination_root>` (o `test -f` del `backlog.md`) ANTES de escribir.
     - Si el workspace ESTA en el espacio de trabajo: escribir cada follow-up con evidencia en `<destination_root>/.agent/collaboration/backlog.md` -> (a) una fila en la tabla `Vista rapida` y (b) una ficha detallada. Campos minimos: `Ticket` (prefijo `WOT-`, siguiente id libre), `Estado: pending`, `delivery_authority: repo_motor`, `Origen: session-<fecha>-<slug>`, `Reactivation: -`, y el criterio binario de aceptacion + la evidencia que lo origino. Respetar el contrato de cola viva del propio `backlog.md` (estados permitidos, columna Reactivation).
     - Si el workspace NO esta montado: DETENERSE y SOLICITAR al usuario que abra/monte el repo de desarrollo del motor (`destination_root`). NO escribir el follow-up en `repo_motor`, NI en el repo_destino de ESTA sesion, NI dejarlo solo en memoria. Emitir la ficha pegable como fallback explicito y marcar el registro como PENDIENTE.
   - Regla unica de no-bloqueo del cierre (X-01/E4): durante el Bloque 1 NO escribas el follow-up
     en disco. PREPARA cada ficha en borrador. La escritura real a
     `<destination_root>/.agent/collaboration/backlog.md` ocurre en el Bloque 5 (post-cierre), DESPUES
     de que `--session-close` termine en verde. Motivo verificado en vivo (E4): el Bloque 3 corre
     `prepush_check --closeout-mode` -> `check_git_tree_clean`, cuya allowlist
     `EXPECTED_CLOSEOUT_RUNTIME_ARTIFACTS` (4 entradas, NO incluye `backlog.md`, match por substring)
     deja el arbol sucio y BLOQUEA el cierre (exit 1). NO se arregla ampliando la allowlist; se
     arregla por ORDEN.
   - **Escribe en Bloque 5, NO commitees:** cuando el cierre ya paso, escribe el backlog. Lo commitea
     el humano/Manager (contrato cola viva). El cierre NO crea commits en el `.git` del workspace.
   - Reporta: por cada follow-up, `[REGISTRADO en <ruta>:<ticket>]` o `[PENDIENTE - workspace no montado]`, con la evidencia citada.

== BLOQUE 2: PASADA ADVERSARIAL SOBRE EL CODIGO GENERADO ESTA SESION (el paso que faltaba) ==
Esta es la barrera critica que el flujo anterior omitia: la salida del Builder nunca se validaba con escepticismo antes de cristalizar aprendizajes.

4. Aplica `prompts/audit_agent_output.md` (su checklist esceptico y clasificacion CEM completos) SOBRE LOS DIFFS DE ESTA SESION, no sobre codigo generico. MODO: solo lectura e inspeccion, NO implementacion. Encuadre especifico para el cierre (el resto lo da el prompt fuente):
   - Encuadre: los "diffs" son los commits productivos de ESTA sesion. Enumeralos con `git log` / `git diff --stat` (cwd=repo_motor). Cita SHAs y rutas reales.
   - Mira especialmente: false-green, root equivocado, fixture drift, scope creep, mock drift, floor assertion (todos definidos en el prompt fuente).
   - Barrera mutation-verified: para cada guard/test nuevo que afirme bloquear un fallo, demuestra que FALLA sin el fix. Un guard que no se demuestra que bloquea no cuenta como barrera.
   - **COPY-RESTORE, nunca `git checkout --` (WOT-2026-039f).** Toda mutacion de mutation-verify se aplica y se revierte por COPIA, jamas con
     git: `cp <f> <f>.premut` -> mutar -> correr el node-id que debe ir RED
     -> `mv <f>.premut <f>`; despues verifica con `git diff --stat` que el
     diff del deliverable SIGUE presente. `git checkout -- <f>` / `git
     restore` BORRAN todo el deliverable NO commiteado -- no solo tu mutacion
     de una linea -- porque el cierre code-only es commit-directo AL FINAL y
     la entrega del Builder vive en el working tree sin commit (leccion
     `obs-mutation-verify-copy-restore-not-git-checkout`). Al terminar la
     pasada, `git status` debe quedar LIMPIO de restos de mutacion; una
     mutacion dejada sin restaurar es hallazgo y BLOQUEA el cierre.
4.bis TRABAJO DELEGADO A HIJOS: INFORME DE CIERRE PARCIAL COMO FUENTE (WOT-2026-104q). Si parte de
   los diffs de esta sesion los produjo un Builder/fork/hijo delegado, su `CIERRE_PARCIAL_<TICKET>.md`
   es la fuente de partida de este punto. Formato, ruta y criterio de rechazo: `prompts/
   builder_invocation_contract.md` Seccion 3.5 (`contract_id: cid-builder-invocation-v1`); no se
   repiten aqui. **Guard de FORMATO (WOT-2026-104s):** el Manager/auditor de este Bloque 2 corre,
   UNA VEZ POR CADA informe delegado que encuentre (puede haber varios hijos/worktrees en la misma
   sesion), antes de leerlo a mano:
   `python scripts/check_child_closeout_report.py --report <worktree-del-hijo>/CIERRE_PARCIAL_<TICKET>.md`.
   Verifica mecanicamente que las 5 secciones `## CP-1`..`## CP-5` estan presentes, en orden, no vacias,
   y que `CP-3` lleva la linea `HIJO TERMINADO` seguida de contenido no vacio (la salida real de
   `git status --short`). Un `rc != 0` es el mismo veredicto que "informe ausente o incompleto" de abajo:
   `cierre NO VERIFICABLE` sin excepcion. El guard NO sustituye la re-ejecucion del contenido citado
   (SHA, diff, rc reales): solo descarta de forma barata los informes mal formados antes de gastar esa
   verificacion. Correspondencia campo -> punto de este checklist:
   - Encuadre (commits/`git diff --stat`) <- `CP-1`.
   - Barrera mutation-verified y COPY-RESTORE <- `CP-2`.
   - 5.ter, SOLO su PRECONDICION del lado del hijo (brazo TERMINADO, mutaciones revertidas por
     COPY-RESTORE, `git status` limpio de restos de mutacion, ver punto 4) <- `CP-3` (linea literal
     `HIJO TERMINADO` + salida real de `git status --short`, que solo puede listar el entregable
     declarado en `CP-1`; y, si el hijo era delegado bajo protocolo trio, sus gates focales sin
     `--level all`). La ejecucion EXCLUSIVA de la suite de cierre es acto del Manager: no la
     acredita ningun campo del informe del hijo.
   - Push (`AGENTS.md` "Push por vuelo") <- `CP-4`.
   - Bloqueos de guards (Seccion 3 del contrato del Builder) <- `CP-5`.
   El informe es evidencia DECLARADA por el hijo, no verificada (CEM: ningun auto-reporte es
   evidencia): el auditor/Manager re-ejecuta lo que cita (SHA, diff, rc). Reduce el coste de la
   verificacion, no la sustituye. Informe ausente o incompleto (incluido un `CP-3` sin la linea
   `HIJO TERMINADO` y su `git status --short`) -> ese trabajo queda `cierre NO
   VERIFICABLE` hasta verificarlo a mano. El fichero no se commitea y se borra antes del Bloque 3.
5. Herramientas de EVIDENCIA de esta pasada (no son las 3 auditorias estructurales). El auditor PROPONE hallazgos; estas skills son consumidoras que IMPLEMENTAN solo si procede y con tu OK:
   - `skills/builder-self-audit/SKILL.md`: las 3 barreras secuenciales del Builder (sintaxis por tipo via py_compile/yaml.safe_load/json.load, completitud multi-archivo, frescura documental PROJECT.md/QUICKSTART.md/TURN.md/STATE.md) deben tener evidencia de salida real, no exit code de un pipe.
   - `skills/builder-run-quality-gates/SKILL.md`: confirma que los gates corrieron via `scripts/run_gates_dispatch.py` (dispatch por deliverable_type), NO invocando ruff/pytest directo (eso evade el audit trail).
   - `skills/code-audit/SKILL.md`: si procede, vulture/deadcode/ruff son generadores de senal, no veredictos; toda categoria DEAD/ABANDONED/LEGACY/SMELL exige triangulacion manual contra git history.
   - `skills/systematic-debugging/SKILL.md`: si la sesion agoto intentos de debug, revisa `execution_log.md` por marcadores de escalado (tope de 3 intentos); un cierre sobre premisa no resuelta es bandera.
   - `prompts/manager_review.md`: confirma que la verificacion mecanica del Manager dispatcho por deliverable_type (ruff/pytest si code|mixed; validate+encoding si docs|research|analysis). Aplicar el gate equivocado invalida la review.

5.bis Triage obligatorio de hallazgos nuevos antes de memoria/backlog. Aplica
   `prompts/_shared/finding_triage_protocol.md` a cada hallazgo del Bloque 2 antes
   de convertirlo en accion:
   - mismo ticket solo si bloquea el criterio de aceptacion o es regresion del
     diff actual;
   - hotfix autonomo solo para bug preexistente que bloquea gate obligatorio,
     1-3 lineas, bajo riesgo, test aislado y sin cambio de contrato;
   - backlog/follow-up si es deuda real con evidencia pero no bloquea el
     deliverable;
   - Contract Formation/ticket nuevo si requiere cambiar contrato, FLT,
     arquitectura o superficie;
   - checkpoint humano si es seguridad/PII/remoto, irreversible o alto
     blast-radius.
   Reporta la clasificacion elegida y la evidencia. No promociones memoria ni
   registres backlog sobre hallazgos sin triage.

5.ter SUITE DE CIERRE CORRE SOLA, CON LOS BRAZOS AUDITORES TERMINADOS (WOT-2026-039f).
   La corrida canonica de cierre (`run_pytest_safe.py --level all`) es un proceso
   EXCLUSIVO sobre el arbol: NINGUNA otra superficie puede estar mutando ficheros
   mientras corre -- ni un subagente/brazo auditor haciendo mutation-verify, ni un
   `Write`/`Edit`/herramienta con filesystem, ni una segunda suite. Antes de
   lanzarla, TODO brazo auditor debe estar TERMINADO (no "casi", no en background):
   su mutation-verify ya revertido por COPY-RESTORE y su `git status` limpio. Medido
   (cierre FP-20260722d): dos corridas de `--level all` quedaron CORRUPTAS
   (`status=started`) por un subagente que mutaba ficheros a la vez, y una mutacion
   quedo sin restaurar. La suite de cierre es el ULTIMO proceso que toca el arbol,
   nunca concurrente con la auditoria que lo mide.
   - **CRITERIO -- hallazgo automatico del SIGUIENTE cierre.** Si al iniciar este
     paso `<repo_motor>/.agent/runtime/pytest-safe/last-run.json` todavia muestra
     `status=started` (corrida huerfana: `started_at` presente, sin `status`
     terminal, el PID del `lock` ya no vive) -- o una entrada de `run_history.jsonl`
     reconciliada a `aborted` con `reconciled_reason: dead_pid` -- eso ES un
     hallazgo: una suite de cierre previa murio a mitad, con altisima probabilidad
     por concurrencia con una mutacion. Reporta el `started_at`, el `lock.pid` y el
     `status` leido, y NO lo trates como ruido. La suite de cierre de ESTA sesion no
     se declara verde mientras ese estatus huerfano no quede explicado.

PUNTO DE CONTROL antes del Bloque 3: la sesion debe estar VERDE y RECONCILIADA. Si el Bloque 2 destapa un false-green o una contradiccion, vuelve al Builder; NO continues.

== BLOQUE 2.5: AUDITORIA DE ARTEFACTOS Y PROCESO DE SESION (WOT-2026-022e, ampliado 026d) ==
Audita los artefactos que los prompts generaron durante la sesion Y el PROCESO que la sesion siguio (prompts disenados, herramientas usadas, rondas de ensemble, decisiones de triage), registrados en el manifest.jsonl de la infra session-scratch (`scripts/init_session_scratch.py`, WOT-2026-022c) y cruzados con el scorecard de ensembles (2.5.i). Es INFORMATIVO: NO bloquea el cierre, con UNA sola excepcion binaria (ver 2.5.f). Su salida alimenta el Bloque 4 (memoria) y el Bloque 5 (backlog), NUNCA un tercer destino persistente. El sub-bloque 2.5.j (PROCESS IMPROVEMENT PROPOSAL) SOLO PROPONE mejoras de proceso; la escritura va por los canales existentes (Bloques 4/5).

2.5.a SKIP si vacio: si `<repo_destino>/.agent/runtime/session/` no tiene sesiones, SALTA este bloque entero (no gastes tokens en carpeta vacia) y dilo: "Bloque 2.5: sin sesiones, SKIP".

2.5.b Fuente UNICA = el manifest, no los logs. Lee cada sesion con la CLI, jamas escrapeando `execution_log` (no tiene schema para reintentos):
   - `python scripts/init_session_scratch.py --project-root <repo_destino> list`
   - `python scripts/init_session_scratch.py --project-root <repo_destino> audit --session-id <sid>` (exit 1 si el manifest es invalido; usa `--report-only` para inventario sin fallar).

2.5.c Metrica de friccion operacional por `prompt_version`. Para cada generator del manifest, agrega: num. de reintentos + `error_count` + `corrected_after_use`. Una friccion alta y concentrada en un `prompt_version` concreto es la senal; el MAYOR ROI es la friccion con los prompts CANONICOS (evidencia: el maiden voyage de 021z cazo 3 defectos de usabilidad de `audit_pipeline_codeonly.md` en su 1er uso real).

2.5.d Regla `prompt_override` (la desviacion recurrente ES el bug): si >=3 sesiones usan la MISMA override (identidad = prompt_name + override_hash) sobre un prompt CANONICO, abre un ticket de refactor de ese prompt canonico. Una override puntual no; la MISMA repetida >=3 veces si.

2.5.e Triage obligatorio de hallazgos: pasa cada hallazgo de 2.5.c / 2.5.d por `prompts/_shared/finding_triage_protocol.md` ANTES de convertirlo en accion. El destino es el Bloque 4 (memoria, si es aprendizaje con evidencia) o el Bloque 5 (backlog, si es follow-up con evidencia), NUNCA un tercer sitio persistente. Sin evidencia verificable -> se descarta.

2.5.f Decision por artefacto (append-only ESTRICTO). Para cada artefacto de sesion decide `kept` / `promoted` / `discarded` y REGISTRALA como EVENTO NUEVO `artifact_decision` en el manifest, CON su `artifact_path`:
   - `python scripts/init_session_scratch.py --project-root <repo_destino> add --session-id <sid> --event artifact_decision --generator <g> --artifact-path <path> --decision <kept|promoted|discarded>`
   JAMAS edites la entrada original: el manifest es append-only. UNICA EXCEPCION BINARIA que SI bloquea: si un artefacto marcado `kept` o `promoted` contiene PII/secret, BLOQUEA ESA promocion (solo esa, no el cierre entero) y trata el hallazgo como incidente de seguridad segun el triage de 2.5.e.

2.5.g Cierre del ciclo de sesion (fail-safe). Archiva la sesion SOLO tras auditoria COMPLETA -- si el cierre falla, conservala intacta para debug: `... archive --session-id <sid>` REHUSA (`status:stop`, `session_intact:True`) si algun `artifact_added` no tiene su `artifact_decision` (invariante de completitud, match por `artifact_path`). Despues, purga las archivadas conservando K=10: `... gc`. FAIL-SAFE: una sesion con un artefacto sin decision NO se archiva, y como `gc` solo toca sesiones ARCHIVADAS, ese artefacto nunca se pierde silenciosamente.

2.5.h Role Fit Review -- dimension ROL (WOT-2026-022k, EXTIENDE la regla prompt_override de 2.5.d). Ademas de detectar friccion por PROMPT, detecta cuando la friccion recurrente pertenece a un ROL y no a un prompt concreto.
   - Atribucion de rol POR JUICIO: el manifest NO tiene campo de rol de agente (`repo_role` es {motor,no_motor,unknown}, otra cosa). Mapea cada generator con friccion a su rol canonico de AGENTS.md (orchestrator / manager / builder / auditor / user) y REGISTRA la atribucion en una tabla `generator -> prompt_version -> rol_atribuido -> motivo -> friccion`. Un generator ambiguo (no atribuible a un solo rol) se queda a nivel de prompt: NO se agrega por rol.
   - Precedencia y NO doble-conteo: la regla `prompt_override` de 2.5.d GANA para el prompt concreto. Si la friccion se concentra en UN prompt (>=3 misma override) -> es refactor de ESE prompt (2.5.d) y esos hits se EXCLUYEN de la agregacion por rol. Ningun hallazgo alimenta a la vez `prompt_override` y Role Fit Review.
   - Disparo de ROLE_FOLLOWUP: SOLO sobre la friccion RESIDUAL (la que queda tras excluir los hits de `prompt_override`) cuando se DISPERSA por >=2 prompts del MISMO rol y recurre en >=3 sesiones. Ese patron dice que el problema es el ROL (su encaje/definicion), no un prompt.
   - Verdictos (distingue "sin datos" de "sin problema"):
     - `SKIP_NO_TELEMETRY`: <2-3 sesiones de telemetria acumulada. Es ausencia de EVIDENCIA, no de problema: un Role Fit Review sin datos es auto-reporte y CEM lo prohibe. SALTA con este verdicto explicito; NO lo llames NO_ROLE_CHANGE.
     - `NO_ROLE_CHANGE`: hay datos suficientes y la friccion no se concentra por rol.
     - `ROLE_FOLLOWUP`: friccion residual por rol -> ficha de ajuste de rol, registrada en el Bloque 5 (backlog) via el triage de 2.5.e.
     - `MEMORY_ONLY`: senal de rol con evidencia pero sin accion de ticket -> Bloque 4 (memoria) via 2.5.e.
   - NUNCA ROLE_HOTFIX: el cierre solo REGISTRA la senal; cambiar un rol (definicion, backend, allowlist) exige ticket propio, jamas edicion de rol en caliente durante el cierre.

2.5.i Cruce con el scorecard de ensembles (WOT-2026-026d, dep WOT-2026-025y). El Bloque 2.5 hasta aqui audita SOLO la friccion de prompts (manifest). Amplia el ambito a lo que la sesion HIZO -- prompts disenados, herramientas usadas, rondas de ensemble, decisiones de triage -- cruzando el manifest con el scorecard:
   - **Eventos de REFERENCIA del manifest** (el mismo `manifest.jsonl`, nuevos eventos de 026d): `prompt_designed`, `tool_used`, `ensemble_ref`, `backlog_triage_decision`. Cada uno lleva un campo `reference` (hash/ruta/id), NUNCA una copia del payload. El scorecard es DUENO del veredicto por ronda; el manifest solo apunta a el (`ensemble_ref.reference` = fila/id del scorecard). Un dato, un escritor: no dupliques el veredicto del scorecard en el manifest.
   - **Cruce**: para cada `ensemble_ref` del manifest, resuelve su `reference` contra el scorecard de la sesion (`session_id` comun, aportado por 025y) y agrega: que backend propuso/adjudico, latencia, evidencia. Para cada `tool_used`/`prompt_designed`, agrega su recurrencia y si coincide con friccion de 2.5.c/2.5.h.
   - **INFORMATIVO** (misma regla que el resto del bloque): NO bloquea el cierre. Si NO hay scorecard de la sesion (o `session_id` no cruza), dilo explicito ("2.5.i: sin scorecard cruzable para esta sesion, SKIP del cruce") y sigue con lo que el manifest si tenga -- ausencia de scorecard no es fallo.

2.5.j PROCESS IMPROVEMENT PROPOSAL (WOT-2026-026d; pieza SEPARADA de `memory_upload.md`, decision usuario 2026-07-16). Con la telemetria de 2.5.c/2.5.h/2.5.i ya agregada, emite propuestas de mejora de PROCESO. Entrada = ledger de sesion + scorecard + prompts usados + herramientas usadas + errores/retries. Salida = propuestas CLASIFICADAS, SOLO PROPONE (no escribe aqui):
   - Clases: `prompt_refactor` / `skill_refactor` / `script_guard` / `memory_candidate` / `backlog_ticket` / `handoff_prompt_defect` / `guardrail_proposal` / `tool_guidance_defect`. Cada propuesta lleva su EVIDENCIA verificable (SHA/diff/exit-code/cita de prompt/fila de scorecard); sin evidencia -> se descarta (mismo umbral que 2.5.e / Bloque 4).
   - **Clases `guardrail_proposal` y `tool_guidance_defect` (2026-10-18, origen: bucle ad-hoc DBL-6 sobre `.agent/planning/PROPUESTA_harness2_mejora_continua_20261018.md`, comparando contra los 8 componentes editables de harness2 -- google-research/harness2, Apache 2.0, "Adapted" no "Ported", ver CREDITS.md).** `guardrail_proposal`: una POLITICA/norma de guardrail YA EXISTENTE (declarada en AGENTS.md o un prompt, no necesariamente un script) resulto estar mal calibrada o incompleta -- distinto de `script_guard`, que es sobre anadir o corregir un CHECK EJECUTABLE nuevo. `tool_guidance_defect`: una instruccion de CUANDO o COMO usar una herramienta (CLI, flag, skill) esta mal o desactualizada -- distinto de un defecto de script (el script funciona bien; la guia sobre cuando invocarlo es la que esta mal) y distinto de `prompt_refactor` (no es el prompt entero, es la instruccion de uso de UNA herramienta dentro de el).
   - **La escritura va por los canales EXISTENTES, no por un tercer destino**: `memory_candidate` -> Bloque 4 (memoria, con confirmacion humana); `prompt_refactor`/`skill_refactor`/`script_guard`/`backlog_ticket`/`guardrail_proposal`/`tool_guidance_defect` -> Bloque 5 (backlog persistente del workspace del motor) via el triage de 2.5.e; `handoff_prompt_defect` -> ver clausula propia mas abajo, NUNCA al backlog generico.
   - **Clase `handoff_prompt_defect` (2026-09-29, conecta este cierre con `session_hop.md`):** si durante esta sesion se ejecuto `session_hop.md` (para arrancar esta misma sesion, o para producir un arranque intermedio) y se encontro un defecto real en su redaccion -- un dato que resulto estar desactualizado sin que el prompt lo detectara, una ambiguedad que causo una ejecucion incorrecta, un contrato de identidad que alguna sesion pudo saltarse cumpliendo la letra pero no el espiritu -- registralo con esta clase. Evidencia obligatoria: la ejecucion concreta donde ocurrio (ID de sesion, informe de arranque, o commit), nunca una opinion abstracta sobre "el prompt podria ser mejor". Esta clase va a un artefacto especifico y citable, `<destination_root>/.agent/planning/PROPUESTA_mejoras_<prompt>_<fecha>.md`, y **antes de escribir esa propuesta, se somete a un bucle adversarial real** (mismo patron recolector->juez del resto de este bloque) -- si el cierre no tiene presupuesto para correr un bucle real, la propuesta se deja marcada `sin verificar por bucle` y su aplicacion queda pendiente de esa verificacion, nunca se aplica directamente al prompt real sin pasar por ese filtro. **Reactivacion de `sin verificar por bucle` (bucle retroactivo WOT-2026-091e, 2026-10-25):** una propuesta marcada asi no queda solo en `.agent/planning/` esperando que alguien la recuerde -- el PRIMER cierre de sesion posterior que la encuentre todavia `sin verificar por bucle` la registra tambien como `backlog_ticket` via el triage de 2.5.e (aunque la clase `handoff_prompt_defect` en si no vaya al backlog generico), para que quede visible y alguien con presupuesto corra el bucle pendiente -- sin esto, la propuesta es invisible para cualquier cierre que no sepa que debe barrer `.agent/planning/` a mano.
   - **CLAUSULA DE PERSISTENCIA (nit revisor 2026-07-16)**: toda propuesta `script_guard`/`backlog_ticket` que SOBREVIVA el triage DEBE materializarse via el Bloque 5 en el backlog persistente. El ledger de sesion es gitignored y se purga (gc, KEEP_LAST_K=10): una propuesta que solo viva ahi es EFIMERA y se pierde. No la dejes en el ledger creyendo que quedo registrada.
   - Promocion de lo aprendido SOLO por Bloques 4/5 post-cierre (verde). Este sub-bloque PROPONE; NUNCA escribe backlog ni memoria durante el Bloque 2.5 (respeta el invariante de arbol de cierre de mas abajo: nada se escribe en `backlog.md` antes de `--session-close`).

== BLOQUE 2.6: PASADA ADVERSARIAL BLOQUEANTE SOBRE EL INFORME DE CIERRE Y LA PROPUESTA DE MEMORIA (WOT-2026-027j) ==
Esta seccion cubre lo que el Bloque 2.5 NO cubre: la validacion adversarial del INFORME DE CIERRE
y la PROPUESTA DE MEMORIA ya redactados (texto/prosa, no diffs de codigo). El incidente real
`cierre FP-20260721d` (2026-07-21) mostro que 2 lentes adversariales sobre el informe cazaron
3 defectos reales (razonamiento circular sin verificar, decision tomada sin analizar los datos,
atribucion reportada como nota al margen) que ninguna gate ve porque no hay exit code que falle.
El Bloque 2.5 es explicitamente INFORMATIVO; este Bloque 2.6 es BLOQUEANTE.

2.6.a Metodo adversarial. Aplica el mismo patron de pasada adversarial usado en el Bloque 2 y
    en el Bloque 2.5: arma un bundle con la prosa del informe de cierre y la propuesta de memoria,
    lanza dos lentes de clase distinta, recopila sus hallazgos y veredictos. El metodo adversarial
    (como se arma el bundle, como se lanzan las lentes, criterio GO/CHANGES) se REMITE a
    `prompts/manager_review.md` + `prompts/audit_agent_output.md` (no lo reimplementa aqui;
    gobierno skill-apunta/prompt-gobierna, X-09).

2.6.b Escribe el sidecar JSON con la forma:
    ```json
    {
      "ticket": "WOT-2026-XXXXX",
      "lentes": [
        {"backend": "<backend>", "verdict": "GO|CHANGES", "hallazgos": [
          {"texto": "<descripcion del hallazgo>", "evidence": "<ruta:linea | exit N | timestamp ISO>"}
        ]}
      ]
    }
    ```
    Cada hallazgo DEBE llevar `evidence` que case un patron verificable (exit code `exit N`/`rc=N`,
    ruta con linea `archivo:N`, o timestamp ISO `YYYY-MM-DD` o `YYYY-MM-DDTHH:MM`). Si un hallazgo
    no tiene evidence verificable, es un hallazgo NO VALIDADO.

2.6.c Corre el guard:
    `python scripts/check_closure_adversarial_pass.py --sidecar <ruta-sidecar>`
    Exit 0 = aprobado; exit 1 = rechazo con motivo en stderr.

PUNTO DE CONTROL antes del Bloque 3/Bloque 4: si `check_closure_adversarial_pass.py` da exit != 0,
NO continues al Bloque 3 ni al Bloque 4 (promocion de memoria) hasta resolver los rechazos.
Mismo patron textual que "PUNTO DE CONTROL antes del Bloque 3" del Bloque 2: detente en el punto
de control, surfacea los hallazgos RECHAZADOS y no cristalizas ni memoria ni cierre hasta que el
guard salga en verde.

== BLOQUE 3: CIERRE CANONICO ==
Invariante de arbol de cierre (v3 P1 delta): antes de correr `prepush_check`/`--session-close`, NINGUN write-surface no incluido en `EXPECTED_CLOSEOUT_RUNTIME_ARTIFACTS` puede haber sido modificado por este flujo (en particular `backlog.md`). Si lo fue, es un error de ORDEN del propio flujo: difiere esa escritura al post-cierre (Bloque 5). El gate no se relaja; el flujo se reordena. LECTURA VIGENTE (WOT-2026-049i): rige la lectura literal (A): modificado por este flujo incluye la superficie ya commiteada; commitear no salva el orden, lo oculta al gate, que solo mira el arbol sucio. Alcance de este flujo: el procedimiento de cierre canonico (Bloque 1 hasta el post-cierre); los commits de backlog hechos en el trabajo normal de la sesion antes de arrancar el cierre no violan este invariante. Ruta conforme para registrar hallazgos: durante el flujo se preparan en borrador y no se escriben en disco; la escritura real es en el Bloque 5 tras el cierre verde y el commit lo hace el humano/Manager.

6. `prompts/orchestrator_session_close_chat.md` es el WRAPPER orquestador. NO reimplementes sus pasos en este prompt: las skills son la fuente canonica. Invoca el comando canonico unico, que ya orquesta todo el pipeline automaticamente:
   - `python .agent/agent_controller.py --session-close --dry-run --project-root <repo_destino>` (previsualiza, no muta), revisa el reporte.
   - `python .agent/agent_controller.py --session-close --project-root <repo_destino>` (ejecuta). Si `STATE.md` ya esta COMPLETED, anade `--force`.
   - El pipeline orquesta en orden: prepush_check (bloqueante), local_audit, validacion de prosa, observaciones por ticket (`session-close-observations`), consolidacion de memoria (`memory-consolidate`), limpieza de sesion, archivado de collaboration/bus/execution_log, manifest check, git clean. NO repitas estos pasos a mano; los scripts sueltos (`local_audit.py`, `session_close_observations.py`, `memory_consolidate.py --dry-run`) son solo para diagnostico puntual.
   - Learnings y changelog (decisiones humanas, fuera del pipeline automatico): `manager-session-closeout` (`skills/manager-session-closeout/SKILL.md`) clasifica learnings local/generalizable/dudoso y escribe `closeout_lessons.md`; `version-changelog` (`skills/version-changelog/SKILL.md`) propone bump SemVer (tags solo con tu OK explicito).
   - VALIDACION post-cierre obligatoria: `python .agent/agent_controller.py --validate --json --project-root <repo_destino>` debe dar `0 errors`. Si aparece `bus_drift` post-archive, reconcilia con `scripts/reconcile_ticket.py --ticket <ID> --reason "post-session-close bus drift"` y revalida. NO fabriques eventos de bus a mano.
   - NO asumas un warning "esperado" de `work_plan.md` ausente tras el cierre. Re-valida siempre contra la fuente viva: si `validate --json` da `0 errors`, documenta `0 errors`; si aparece una warning nueva, tratala como senal real del estado presente, no como folklore del cierre anterior.
   - `TURN.md` puede quedar en `ROL=MANAGER`, `ACCION=CREATE_PLAN`, `Plan ID: N/A` inmediatamente despues del cierre. Eso NO bloquea el cierre si `validate --json` sigue en `0 errors`. El siguiente bootstrap/arranque de ticket debe regenerarlo; no lo eleves a hallazgo si no rompe validacion.

== BLOQUE 3.5-BIS: COORDINACION CROSS-SESION ANTES DE PUSH (WOT-2026-104d) ==
Antes de que el humano ejecute el `git push` a `main` que cierra Bloque 3, esta
sesion declara su intencion a cualquier otra sesion T3 activa -- hoy ese aviso
era disciplina ad-hoc por `SendMessage` informal, no un paso del propio
prompt. Este bloque lo hace explicito y deja su propio recibo citable en el
informe de cierre. `ListAgents` no filtra por repo (lista todas las sesiones
T3 visibles de la cuenta, sin importar en que worktree operen): no intentes
filtrar tu por repo o superficie antes de contactar -- el mensaje del punto
(b) ya lleva el detalle (SHA, ficheros, categorias de riesgo) para que cada
sesion contactada decida ELLA si le afecta.

3.5-bis.a `ListAgents` para enumerar las sesiones T3 activas ahora mismo. Si el
    listado sale vacio, no hay nadie que coordinar: documenta "Bloque 3.5-bis:
    ListAgents vacio, sigue sin coordinacion" y continua al push sin mas
    tramite (NON-GOAL: esto no bloquea un push en solitario).

3.5-bis.b Si `ListAgents` devuelve una o mas sesiones, `SendMessage` a cada una
    declarando el contrato minimo (el mismo que especifico en vivo la sesion
    hermana que origino este ticket, cierre WOT-2026-104a/103f/104b
    2026-10-18):
    1. El SHA local exacto que se va a pushear (`git rev-parse HEAD`, no solo
       el nombre de la rama).
    2. La lista de ficheros tocados contra el merge-base
       (`git diff --name-only <merge-base>..HEAD`), senalando explicitamente
       si alguno cae en una de estas dos categorias de riesgo (pueden chocar
       en CONTENIDO aunque los ficheros sean disjuntos de los de la otra
       sesion):
       - superficies GENERADAS (`ROUTER.md`, `INDEX.md`, cualquier cosa
         regenerada por un `--check-index`);
       - superficies TRANSVERSALES de alto blast radius (`.pre-commit-config.yaml`,
         `AGENTS.md`, `CLAUDE.md`, `conftest.py`, `uv.lock`).
    3. Confirmacion de que esta sesion ya corrio su propio gate de
       frescura/suite (Bloque 3) antes de pedir luz verde.
    Pide confirmacion EXPLICITA de cada sesion contactada.

3.5-bis.c Define un plazo de espera razonable antes de continuar (una ronda de
    trabajo de esta sesion sobre otros pasos del cierre es suficiente; no
    bloquees indefinidamente esperando una respuesta). Si al llegar el momento
    de pushear no hay respuesta de alguna sesion contactada, o la respuesta no
    es una confirmacion clara, trata ese caso como `NO VERIFICABLE` -- nunca
    silencio = OK por defecto -- y declaralo explicitamente, por sesion, en el
    informe de cierre.

3.5-bis.d Si cualquier sesion contactada senala solapamiento real sobre las
    categorias de riesgo del punto (2), DETENTE: no fuerces el push. Escala al
    humano con el solapamiento citado (que sesion, que ficheros, que
    categoria) para que decida como secuenciar ambos trabajos.

MUTATION/CONTROL (recibo citable, no solo prosa): el informe de cierre debe
nombrar, para este bloque, exactamente uno de estos CUATRO estados -- "sin
sesiones activas (ListAgents vacio)", "coordinado (N sesiones confirmaron)",
"NO VERIFICABLE (sesiones sin confirmar: <lista>)", o "DETENIDO (solapamiento
real senalado por <sesion>: <ficheros/categoria>, push NO ejecutado, escalado
al humano)". Un cierre que pushee sin que el informe mencione el Bloque
3.5-bis en absoluto es un paso SALTADO SIN DECLARAR, detectable por una
lectura del informe igual que el resto del Bloque 3.

NON-GOALS: este bloque no implementa un lock distribuido real entre sesiones
(infraestructura mayor, fuera de alcance); no bloquea el push si no hay ninguna
sesion T3 activa que coordinar.

== BLOQUE 4: PROMOCION DE MEMORIA (decision, no escritura ciega) ==

4.0 OPTIMIZACION DEL SISTEMA DE MEMORIA (la MEDICION es automatica en cada
`--session-close`; APLICAR el piloto es opcional, solo si dispara). El piloto
NO es parte del cierre obligatorio: es una capacidad que el cierre PUEDE
disparar cuando el estado medido de L1/L2/L3 lo justifica. Hermana
del disparador de suite (Bloque 3.6): mismo patron recolector->juez, mismas
dos condiciones duras, mismo formato "SOLO un piloto por corrida".
   - RAIZ Y MEDICION MECANICA (WOT-2026-089e). Los cuatro criterios se miden
     sobre DOS raices, SIEMPRE por separado y con la raiz EXPLICITA: el
     `repo_motor` Y el `repo_destino`. NUNCA sobre "la raiz que tengas a
     mano": los comandos de abajo son rutas relativas a CADA raiz, el cierre de
     un destino consolida solo el destino, y por eso el L1 del motor llego a
     97 % de ruido sin que nada lo viera (medido 2026-10-01: el 4.0 se calculo
     sobre el destino, "L2 17/27, no dispara", con el motor en L2 30/30). La
     medicion la hace un camino que corre solo -- el paso `memory_health` de
     `--session-close` y la linea de salud del hook `session_start_hook.py` --
     y a mano:
         python scripts/check_memory_health.py --motor-root <repo_motor> --project-root <repo_destino>
     Publica por raiz el denominador y cuales de (a)-(d) disparan. La linea de
     salud del hook NO evalua (c) (`--skip-validate`, para no frenar el
     arranque): (c) solo lo miden el paso de cierre y el script a mano. Si el
     script y el texto de abajo divergen es un bug del script y prevalece este
     texto (los umbrales viven en el script y un test los contrasta con este
     bloque).
   - Disparador (MEDIBLE, no "por si acaso"). A diferencia del disparador de
     suite, NO hay `run_history.jsonl` equivalente para memoria (no existe
     tendencia entre corridas que medir hoy) -- el disparador es sobre
     ESTADO ACTUAL. Los comandos de (a)-(d) DEFINEN cada criterio; NO los
     ejecutes a mano sobre la raiz que tengas a mano: usa
     `check_memory_health.py` con la raiz explicita. Dispara si se cumple
     CUALQUIERA:
     (a) `grep -c "^#### R-" .agent/runtime/memory/memory_rules.md` >= 90%
         de `MAX_L2_RULES` (scripts/memory_consolidate.py:46, hoy 30 ->
         umbral 27);
     (b) `MEMORY.md` desfasado: su fecha de generacion es mas antigua que
         la entrada mas reciente del archive portable
         (`.agent/runtime/memory/archive/observations.*.jsonl`) en mas de
         7 dias (el script usa como proxy la fecha de MODIFICACION de los
         ficheros, no la de su contenido);
     (c) `python scripts/validate_observations.py --strict --file
         <raiz>/.agent/runtime/memory/observations.jsonl` sale != 0 (SIN
         `--file` valida SIEMPRE el L1 del MOTOR y no el de la raiz: medido
         2026-10-01, desde el destino decia EXITOSA mientras el L1 del destino
         fallaba con 3 errores) (schema-drift activo: la Fase de promocion del paso 7 ya esta
         bloqueada por el Bloque 4 principal, pero el drift en si mismo es
         señal de que el sistema de memoria necesita atencion estructural,
         no solo la entrada nueva).
     (d) `python scripts/memory_consolidate.py --dry-run` reporta mas de
         500 entradas totales en `observations.jsonl` (L1 vivo; el script
         cuenta las lineas parseadas de L1, que es lo que significa SIN rotar)
         **Y** el ratio `dropped / total` (ruido) reportado por el mismo
         dry-run supera 80% (medido 2026-09-28: el mecanismo de rotacion --
         mover lo `archivable` a `archive/` y reescribir L1 solo con
         `recent` -- YA EXISTE en `_apply_consolidation`,
         scripts/memory_consolidate.py, pero es NORMA sin barrera: nada lo
         invoca solo, y L1 acumulo 3313 entradas, **98.6% ruido**, sin que
         ningun cierre lo rotara). **Correccion tras bucle de gobierno L720
         (Codex, 2026-09-28):** un umbral de SOLO tamano absoluto (500) es
         insuficiente -- un L1 grande pero mayormente sano (poco ruido) no
         deberia disparar igual que uno dominado por ruido; de ahi la
         condicion compuesta (tamano Y ruido), no tamano solo. Ambos
         numeros (500, 80%) son KNOBS, no valores medidos optimos --
         ajustalos si la cadencia real de escritura de L1 lo justifica.
         Codex tambien senalo (NO VERIFICABLE con el fragmento parcial
         revisado, confirmado limpio tras leer `main()` completo) que
         `archivable` se recalcula dos veces (una implicita dentro de
         `_run_pipeline`/`stats['archived']`, otra explicita en `main()`
         antes de `_apply_consolidation`) -- redundancia de computo, NO
         bug: ambas pasadas usan la MISMA logica (`split_by_age` sobre las
         mismas entradas filtradas) y dan el mismo resultado. Declarado
         aqui como candidato de limpieza NO bloqueante, fuera de alcance
         de este umbral.
     Los cuatro los calcula `check_memory_health.py` sobre los ficheros REALES
     de CADA raiz, no la memoria del agente; CITA el resultado por raiz
     (denominador incluido: entradas parseadas, ruido, reglas).
   - Si dispara: `prompts/memory_optimization.md` (contract_id
     cid-memory-optimization-v1). Es RECOLECTOR -> JUEZ: lee el estado real
     de L1/L2/L3 + `get_memory_tier_status()`; NUNCA optimices desde la
     intuicion ("parece que hay poca memoria" sin medir -- ver TRAMPA-1 del
     prompt: un `MEMORY.md` desfasado no es "poca memoria", es "indice sin
     regenerar").
   - Non-goals que el cierre debe hacer respetar: NUNCA relaja
     `validate_observations.py --strict`, NUNCA borra entradas del archive
     sin el gate de evidencia ya existente, NUNCA resuelve por su cuenta
     una decision de producto pendiente (WOT-2026-025o, WOT-2026-042e) --
     esas son tickets propios, no piloto de este prompt. Un piloto exige
     before/after medido y guard; sin las DOS condiciones duras del PASO 2
     de `memory_optimization.md`, no se aplica.
   - Si NO dispara: dilo con los NUMEROS reales DE CADA RAIZ (`L2 <N>/<MAX_L2_RULES>
     reglas; MEMORY.md generado <fecha>, archive mas reciente <fecha>;
     validate_observations.py exit 0`), no con la formula vacia. Si no
     puedes computarlos: `disparador NO VERIFICABLE: <razon>`.

7. `prompts/memory_upload.md` es GATE de pre-escritura (propose-before-write), NO un volcado al final. Para CADA aprendizaje:
   - Declara el destino ANTES de escribir: Claude privada / portable motor (repo_motor) / portable destino (repo_destino) / varios.
   - Distingue OBSERVACION (hecho objetivo, lo posee session-close-observations) de LEARNING (regla generalizable con evidencia, lo posee manager-session-closeout). No los mezcles en el mismo tier.
   - Sin evidencia verificable (diff/commit/test/exit-code/evento-bus) no hay entrada portable: degrada a dudoso o descarta.
   - Gate de schema-drift: si `observations.jsonl` esta en drift, NO se admiten entradas portables nuevas. Valida contra `skills/_shared/ap-schema.md` con el validador ejecutable `python scripts/validate_observations.py --strict --file <archive>` (exit 0). NO uses `bus/memory_loader.py` como validador: es un loader tolerante ("never raises", devuelve strings vacios ante JSON corrupto), NO valida schema -> da falso-verde. La barrera real es `validate_observations.py --strict`.
   - Promocion a repo_motor (engine/meta) exige confirmacion humana explicita. Las alas portables no se escriben sin aprobacion.
   - Si el Manager detecto un false-positive o fixture drift en el Bloque 2, ese "aprendizaje" NO se cristaliza como hecho: el loop de feedback lo bloquea.

PROPIEDAD DE ARTEFACTOS (quien escribe que, para evitar triple-write ciego):
- `observations.jsonl`: lo posee session-close-observations (observaciones) + manager-session-closeout (learnings locales). memory-consolidate solo dedupe/archiva; nunca lo reescribe a mano.
- `UPSTREAM_LEARNINGS.md`: lo posee manager-session-closeout (generalizables/dudosos con TTL).
- `closeout_lessons.md`: puente para el siguiente manager-create-work-plan; lo posee manager-session-closeout.
- `CHANGELOG.md` + ficheros de version: los posee version-changelog.
- `MEMORY.md`: lo regenera memory-consolidate; no se edita a mano.
- `backlog.md` del workspace del motor (`<destination_root>/.agent/collaboration/backlog.md`): lo prepara el Bloque 1.3.7 y lo escribe el Bloque 5 (post-cierre verde) (follow-ups del motor con evidencia). Un follow-up-ticket NO es una entrada de memoria: registralo SOLO en el backlog, no lo dupliques en `observations.jsonl`/`UPSTREAM_LEARNINGS.md`. La memoria documenta el aprendizaje; el backlog agenda el trabajo. El cierre del destino escribe el archivo pero NO commitea el `.git` del workspace.

== BLOQUE 5: REGISTRO DIFERIDO DE FOLLOW-UPS (post-cierre verde) ==
8. Con `--session-close` en verde y el arbol limpio, materializa los follow-ups PREPARADOS en 1.3.7: **aplica primero el DEDUPE de tres superficies (definido en 8.bis, ver abajo)**, escribe fila Vista rapida + ficha en `backlog.md`, corre `check_backlog_contract.py`, reporta `[REGISTRADO en <ruta>:<ticket>]`. NO commitees. Registrar follow-ups nunca debe poder bloquear el cierre que los origino.
   - **DEDUPE OBLIGATORIO, identico al de 8.bis (WOT-2026-047w).** Antes de escribir CADA follow-up propio, aplica **la misma clausula DEDUPE que define 8.bis** sobre las MISMAS tres superficies (`backlog.md` vivo, `_archive/backlog_done.md` y el archive de memoria `observations.YYYY-MM.jsonl`), con la MISMA regla de lectura completa de cada hit. **El criterio vive UNA sola vez, en la clausula DEDUPE de 8.bis; esta linea REMITE a ella, no la redefine** (si divergieran, prevalece 8.bis).
   - **Por que estaba aqui el agujero, y no en 8.bis:** el paso 8 es la via por la que una sesion ficha SUS PROPIOS hallazgos -- la mas frecuente con diferencia -- y era exactamente la que no comprobaba si el hallazgo ya estaba fichado. La leccion del incidente fundacional (2026-07-22, 4 duplicados en un dia, **tres de ellos declarando haber buscado duplicados**) se escribio en `memory_upload.md:18-52` y en 8.bis, pero NO aqui.
   - **Salida EXACTA y obligatoria por cada follow-up**, del vocabulario cerrado: `[DEDUPE: YA CUBIERTO por <WOT-id> -> no se da de alta]`, `[DEDUPE: AMPLIAR <WOT-id> -> se amplia la ficha existente, no se crea fila]` o `[DEDUPE: SIN VECINOS -> alta nueva]`. Un follow-up registrado sin una de estas tres marcas es un alta sin dedupe.
   - **Ningun guard del arbol caza esto:** `check_backlog_contract.py` detecta duplicados solo por id EXACTO, asi que dos ids distintos con el mismo contenido pasan. El dedupe es NORMA asistida por senal, no barrera; por eso la marca de salida es obligatoria.

8.bis FUSIoN DEL `backlog_inbox/` (tickets preparados por SESIONES DE DISEnO paralelas). Ademas de tus propios follow-ups (paso 8), fusiona las fichas que una sesion de diseno read-only dejo en `<destination_root>/.agent/collaboration/backlog_inbox/*.tickets.md` (buzon de un-escritor: solo diseno escribe ahi, solo tu -desarrollo- escribes `backlog.md`; asi no hay carrera). Por cada ficha, con el arbol ya limpio y post `--session-close`:
   - Aplica el MISMO gate de evidencia que el paso 8 (una ficha sin evidencia verificable no se fusiona: se deja o se degrada).
   - DEDUPE (AMBAS superficies, lectura completa): comprueba que no exista ya una fila equivalente en `backlog.md`; si existe, vincula/absorbe, no dupliques (la ficha declara el ticket vivo relacionado cuando lo hay). El barrido cubre `backlog.md` vivo, `_archive/backlog_done.md` Y el archive de memoria (`.agent/runtime/memory/archive/observations.YYYY-MM.jsonl`): medido 2026-07-22, un "hallazgo" que ya era una ficha del cierre anterior paso porque el dedupe se hizo SOLO contra el archive de memoria y nunca contra el backlog. LEE ENTERO cada hit: no descartes por el TITULO ni por el id -- las lecciones se redactan como reglas ABSTRACTAS y los candidatos como casos CONCRETOS, asi que los titulos no se parecen aunque el contenido sea el mismo (ese fue el 3er duplicado del mismo dia: la entrada aparecio en los hits y se descarto por su titulo). Ayuda mecanica opcional, generador de SENAL y nunca veredicto: `python scripts/find_similar_signals.py --text-file <candidato> --archive <motor>/.agent/runtime/memory/archive/observations.2026-07.jsonl --backlog <destination_root>/.agent/collaboration/backlog.md --backlog <destination_root>/.agent/collaboration/_archive/backlog_done.md` (no decide, no bloquea, siempre exit 0 con o sin vecinos).
   - Asigna el SIGUIENTE WOT-id libre contra `backlog.md` RE-LEiDO + el set `reserved_ids` de esta misma ejecucion (los ids que el paso 8 ya asigno): asi el paso 8 y este 8.bis no calculan "siguiente libre" contra el mismo snapshot y no colisionan. Escribe la fila `Vista rapida` con las OCHO celdas obligatorias en orden (`Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation`; Estado del vocabulario cerrado -- `pending` para un ticket nuevo; Reactivation `-` salvo estados que exijan trigger) + la ficha detallada; corre `check_backlog_contract.py` (si falla, la fila esta mal formada: corrigela, no fuerces el cierre). Reporta `[FUSIONADO desde backlog_inbox: <FP-...> -> <WOT-id>]`.
   - LIMPIEZA POR LISTA CERRADA (WOT-2026-060h). Borra SOLO los ficheros con RECIBO FUSIONADO / AMPLIADO / ABSORBIDA del propio reporte de fusion. PROHIBIDO comodin/glob (`rm inbox/*.tickets.md` o similar) -- el incidente 2026-08-28 borro una ficha que aterrizo DURANTE la fusion por usar patron abierto. Limpia con `rm inbox/<nombre-concreto>.tickets.md` UNO POR UNO, solo si su nombre aparece en el reporte con recibo de fusion/extension.
   - RECIBO DE RESIDUO (WOT-2026-060h). Tras fusionar y limpiar por lista cerrada, haz un censo del inbox: enumera TODA `*.tickets.md` restante. Nombra explicitamente cada fichero SIN recibo de fusion -- esos son residuos (fichas que aterrizaron durante la fusion y NO se procesaron). Si el inbox esta vacio: recibo vacio (`[8.bis residuo: inbox vacio]`), sin WARN. Si quedan residuos: reporta `[8.bis residuo: <lista de nombres sin recibo>]` con la lista explicita. La lapida de `INCIDENTE-20260828` sigue viva (convive) pero YA NO es la unica red: el recibo de residuo es la barrera nueva que detecta antes de que el proximo cierre la encuentre.
   - Una ficha con `delivery_authority: repo_motor` (follow-up del motor descubierto en diseno) se registra igual en `backlog.md` del workspace; NUNCA se escribe en `repo_motor`. NO commitees. Contrato del buzon: `orchestrator_session_bootstrap_design.md` (arranque de diseno) y `orchestrator_session_close_full_audit_design.md` (cierre de diseno).
   - RECIBO DEC (WOT-2026-042w la NORMA, WOT-2026-042x la BARRERA): toda ficha deja un recibo en una de las TRES formas exactas -- `DEC-<id> (motor)`, `DEC-<id> (destino)` o `DEC-no-aplica: <motivo>` (motivo escrito; vacio o "n/a" no vale) -- y un `DEC-<id>` citado debe EXISTIR en el registro que su scope declara. Esta linea DOCUMENTA el criterio; NO es el mecanismo: el guard `scripts/check_dec_receipt.py` esta cableado en `scripts/prepush_check.py` (closeout), porque `check_guard_wiring.py:11` no cuenta los prompts como superficie -- "Prompts, skills, comentarios, docstrings y TESTS no son superficies: son normas". Las fichas anteriores a `GRANDFATHER_CUTOFF` degradan a WARN dentro del propio guard.

8.qua PODA OPCIONAL DEL SCRATCH DEL HARNESS (higiene, NUNCA bloquea el cierre).
   El harness (Claude Code) crea un directorio por SESION bajo
   `<TEMP>/claude/<proyecto>/<session-uuid>/` (`scratchpad/` + `tasks/`) y nadie
   lo poda. **NO lo crea el motor**: medido 2026-08-25, `grep` de esa ruta sobre
   `scripts/` da 0 hits. Es acumulacion normal de un directorio efimero.
   - **NO CONFUNDIR con `WOT-2026-059d`**, que es OTRA fuga: aquella vive en la
     RAIZ del TEMP, la crean los tests del motor (`_make_repo` + `git init`) y NO
     se arregla podando -- se arregla limpiando en el propio test. Este paso no
     la toca, y podarla no cerraria aquel ticket.
   - EVIDENCIA FECHADA (snapshot 2026-08-25, NO criterio): 1.769 sesiones
     acumuladas en 43 proyectos; 1.502 sin tocar en >14 dias. El coste no es
     espacio (~cientos de KB por sesion) sino INODOS y latencia: recorrer el TEMP
     llego a colgar un comando >2 min. **Re-mide tu; el numero se mueve.**
   - Herramienta: `python <repo_motor>/scripts/prune_session_scratch.py`
     - **DRY-RUN por defecto**: sin `--apply` no borra nada, solo censa.
     - `--days N` conserva lo tocado en los ultimos N dias (default 14). La
       exclusion es por `mtime` (propio y de los hijos), asi que **la sesion VIVA
       que ejecuta este cierre queda protegida sin conocer su id**.
     - Frontera dura: solo borra bajo `<TEMP>/claude/`; cualquier ruta fuera
       aborta.
   - Corre SIEMPRE el dry-run primero y CITA su censo. `--apply` es decision del
     operador: es IRREVERSIBLE y el criterio de "sesion muerta" es suyo, no del
     repo. **No lo ejecutes por iniciativa propia en un cierre autonomo.**
   - Reporta: `[SCRATCH: <total> sesiones, <n> candidatas >Nd -- dry-run]` o
     `[SCRATCH: podadas <n>]` si el operador autorizo `--apply`. Si el paso no se
     corre, dilo: `[SCRATCH: no ejecutado]`. Nunca bloquea el cierre.

8.ter CIERRE DEL ESTADO DE LOS TICKETS TRABAJADOS (WOT-2026-026t). Los pasos 8 y 8.bis solo AÑADEN filas (follow-ups nuevos, fichas del inbox); ninguno cierra el estado de lo que ESTA sesion entrego. Ese hueco es el que produjo la fuga medida, asi que el cierre de estado es un paso PROPIO, no un efecto colateral de los anteriores.
   - **Cerrar un ticket es un TRASPASO, no un cambio de etiqueta.** Un estado terminal NO vive en la cola viva: la fila se MUEVE de `backlog.md` a `.agent/collaboration/_archive/backlog_done.md` con un estado terminal (`completed`/`done`/`closed`/`absorbed`/`superseded`/`blocked-final`/`not-pursued`) y su EVIDENCIA de aterrizaje en la celda `Reactivation` (`commit:<sha>`, o el ticket que lo absorbe). Escribir `completed` en la cola viva es la violacion que el gate bloquea.
   - **Despues de mover la fila, ordena terminalizar SOLO el bloque del ticket archivado** en `.agent/planning/ticket_contracts.md`: usa un estado terminal del vocabulario canonico y anade una linea `closed:` o `Evidence:` con la misma evidencia de aterrizaje ya exigida. No inventes un commit ni toques bloques de otros tickets. Si el ticket no tiene bloque, registra literalmente `[8.ter contrato: <id> sin bloque]` y no lo pases al guard.
   - **El fallo SILENCIOSO es el inverso, y es el que se midio:** una fila archivada que conserva un estado VIVO es trabajo pendiente guardado como historia -- la cola no lo lista y el archivo lo declara pendiente, asi que queda invisible en LAS DOS superficies. Medido 2026-08-04: 18 filas asi (9 de 8 celdas y 9 mas rotas por un pipe, que ni el primer guard veia). Ninguna era trabajo perdido, pero todas llevaban semanas fuera de la vista. **Si el ticket NO esta entregado del todo, NO se archiva:** se queda en la cola viva con un estado vivo (`ready-for-review`, `completed-partial`, ...). Archivar "para dejarlo limpio" es justamente lo que crea la fuga.
   - **Sin evidencia de aterrizaje no se archiva.** Ejecuta exactamente `python <MOTOR_ROOT>/scripts/check_backlog_commits_landed.py --motor-root <MOTOR_ROOT> --project-root <repo_destino> --git-repo <arbol_donde_se_integro> --ref origin/main --only-ids <id>...` pasando SOLO los ids archivados como entregados en ESTE cierre; los cerrados sin commit, por ejemplo `superseded`, se nombran aparte y no se pasan. `--git-repo` es el arbol donde se integro porque su HEAD decide que es un pendiente. Reporta el rc literal: rc 0 significa comprobacion superada, rc 4 significa commit perdido y para, rc 5 significa evidencia sin prueba y para, y rc 6 significa fila mal formada y para. `PENDING_GROUPED_PUSH` se informa como pendiente y esta PROHIBIDO escribir "publicado". El asunto de otro commit no prueba nada: si el trabajo aterrizo con otro sha, cita en la celda el sha que aterrizo y quita el viejo de la celda. La auditoria entera, sin `--only-ids`, es un informe a demanda, en segundo plano, y no bloquea el cierre. Si el trabajo se hizo sin citar el id, dilo en `Reactivation` con un trigger estructurado (`condition:<slug>`) y su verificacion, en vez de inventar un commit.
   - **Verifica por comando, nunca de memoria:** `python <MOTOR_ROOT>/scripts/check_backlog_contract.py --project-root <repo_destino>` -> exit 0 obligatorio. El gate audita AMBAS superficies: rechaza terminal-en-cola-viva, estado-vivo-en-archivo y una etiqueta desconocida colandose como cierre (una errata como `competed` NO pasa por no ser un estado vivo).
   - **Verifica tambien los contratos archivados por comando:** invoca exactamente `python <MOTOR_ROOT>/scripts/check_contract_backlog_reconcile.py --project-root <repo_destino> --require-terminal-for <id>...`, pasando SOLO los ids EXACTAMENTE archivados en este cierre, nunca ids de otro cierre. Exige `rc=0` y reporta el `rc` literal.
   - NO commitees (misma regla que 8 y 8.bis): lo commitea el humano/Manager.

VALIDACION FINAL: `python .agent/agent_controller.py --validate --json --project-root <repo_destino>` -> exige `0 errors`. Reporta exit code real.

Recordatorio: responde con conclusiones etiquetadas (VERIFICADO/INFERIDO/NO VERIFICADO) y evidencia citada (SHA, ruta, exit code), no con volcados de archivos. Si algo sale en rojo, DETENTE en el punto de control correspondiente y surfacea la contradiccion antes de tocar memoria.
```

---

## Cuando usarlo

- Al cerrar una sesion que toco codigo del motor o del destino, ANTES del cierre
  canonico, para auditar adversarialmente los diffs de la sesion.
- Como fase previa recomendada de `orchestrator_session_close_chat.md`.

## Cuando NO usarlo

- Para el **Bloque 3 (cierre canonico) con un ticket aun en `IN_PROGRESS` o un
  vuelo abierto**: NO corras `--session-close` (borraria el estado de
  continuacion). Los Bloques 1/2/2.5 SI se pueden correr como auditoria
  mid-flight read-only (ver "Dos modos" arriba, WOT-2026-029c); lo prohibido a
  mitad de vuelo es el Bloque 3, no la auditoria.
- Para arrancar una sesion nueva (usa `orchestrator_session_bootstrap.md`).
- Como sustituto del cierre operativo: esta pasada audita y precede; el cierre
  real lo ejecuta `agent_controller.py --session-close`.
