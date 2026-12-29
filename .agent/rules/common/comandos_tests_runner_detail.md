# Detalle de "Comandos principales" -- runner de tests (capa 2 de la piramide)

> **Procedencia:** pasada de optimizacion 2026-10-23, HEAD base `02aba94a803a`. Seccion
> origen (verbatim abajo):
> - `## Comandos principales` -- bullet "Tests" de `AGENTS.md`
>
> Extractores por encabezado: leer este modulo; la cuspide solo conserva la directiva.

**Ownership:** este modulo conserva VERBATIM el bullet origen de `AGENTS.md` listado en su
cabecera de procedencia. La cuspide conserva encabezado, directiva (prohibicion) y puntero.
Este modulo es `referencia-bajo-demanda`: se consulta al depurar una coleccion de pytest fallida,
no en cada sesion. En divergencia de CONTENIDO manda este modulo; toda modificacion de uno
exige revisar el otro en el mismo commit.

## Por que NO usar `python -m pytest` directo sobre tests que importan el controller

Al insertar `.agent/` en `sys.path`, `runtime` puede resolver a `.agent/runtime/` (que tiene
`__init__.py`) en vez de `<motor>/runtime/`, y la coleccion falla con
`No module named 'runtime.project_root'`.

`scripts/run_pytest_safe.py` configura el entorno correcto y ademas incluye la barrera de
state-leak (falla si la suite muta `.agent/collaboration/`). Usar siempre ese runner en vez de
invocar `pytest`/`python -m pytest` directo sobre tests que importan el controller.

## Suite canonica (`--level all`): como lanzarla (medido 2026-12-07)

Duracion medida: 55-62 min (27-nov) -> 83 (6-dic) -> 111-115 (7-dic); ~18.400 tests. El 7-dic el
salto fue de lentitud POR TEST con las mismas filas, no de tests nuevos. El estimador del runner
es la mediana de TODO el historico finalizado (sin recencia) y subestima una serie creciente.
- **Lanzar DESACOPLADA** (proceso independiente de Windows, salida a fichero), nunca como tarea en
  segundo plano de una herramienta con tope: el tope maximo de esas tareas es de 2 h y la suite lo
  roza (la 3a corrida del 7-dic murio a las 2 h exactas, sin resultado). El runner tiene su propio
  tope, `MAX_RUNTIME_SECONDS` (14400 por defecto).
- **Presupuesto:** usa max(ultimas 3 corridas) x 1,25 como aviso, no la ETA impresa.
- **Tras matar o abortar una suite**, antes de la siguiente borra `tests/sandbox/test_runtime/session_*`:
  los directorios huerfanos los purga el setup de la sesion siguiente y lo paga ella (medido: un
  test aislado paso de 334 s a 64 s al desaparecer la pila; ver el docstring de WOT-2026-013i en
  `tests/conftest.py`).
- **Sin carga paralela pesada** durante la corrida (escaneos de historial, otros pytest, lentes
  locales) y con variables de entorno fijas: `PYTHONUTF8` cambio entre el 6 y el 7-dic y el runner
  documenta que altera resultados en Windows. El entorno del arranque queda en `run_history.jsonl`.
- Un `-k` o una corrida parcial NO sustituye a la suite completa (ver `AGENTS.md`).
- **Un rojo por tiempo no se atribuye a la carga sin repetirlo:** repite la prueba con su tope
  alargado (en un arbol aparte, sin commitear) y mira que pasa dentro de la espera (excepcion
  tragada, espera sin avance, dos procesos a la vez). Que pase con tope largo es un dato, no un
  verde de la suite; y entre la congelacion y la suite final no se lanza (norma 4 de abajo).
  Medido 2026-12-24: bajo la roja del cerrojo habia dos procesos dentro a la vez (WOT-2026-136r).

## Sellar con la suite en paralelo (WOT-2026-074f)

Solo con un registro de aceptacion vigente. Con el, el paso PS13 de la presuite del motor no pide
el ensayo en paralelo y escribe en `PS13.log` la orden entera, ya con sus valores:

```
cd <clon>
<clon>\.venv\Scripts\python.exe scripts/run_pytest_safe.py --level all --xdist-workers <procesos del registro> --shard-acceptance-registry <ruta absoluta del registro>
```

- **Se lanza a mano,** copiando esa orden, y desacoplada como la serie. A `launch_suite_detached.py`
  se le da la segunda linea ENTERA detras de `--`; sin ella ese lanzador corre la serie:
  `<python> scripts/flight/launch_suite_detached.py launch --clone <clon> --out-base <carpeta> --ops-dir <vuelo> -- <la segunda linea>`.
- **Entorno:** sin `AGENT_PROJECT_ROOT`, `PYTHONIOENCODING` ni `PYTHONUTF8`. Una ruta con espacios sale
  entre comillas; si es la del interprete, en PowerShell se pone `&` delante.
- **Donde se busca el registro:** en `PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY` y, si no esta, en
  `.agent/config/shard_acceptance_registry.json` del clon. La variable hace falta en la consola que
  lanza el cierre (`close_pipeline.py`); en la suite no, porque la ruta va en la orden.
- **`<procesos>` es el numero del registro.** Con otro, o con `auto`, el corredor cae a la serie.
- **Sin las dos opciones se sella en serie, como siempre.** Sin registro vigente, PS13 pide el ensayo y
  dice por que el registro no vale.
- **Ante un rojo en paralelo** no se toca el clon y se sella en serie ese mismo commit
  (`flight_push_policy.md`, WOT-2026-069p). El corredor no admite otra paralela de ese commit en ese clon.
- **Que anula el registro:** un cambio en `tests/conftest.py`, en `scripts/run_pytest_safe.py` o en la
  version de `pytest-xdist`. Se vuelve a la serie y hay que contar otra vez los tres cierres.
- **La integracion continua sigue corriendo la suite en serie en cada push.** Si sale roja y la
  paralela fue verde, se retira el registro hasta saber por que.

## Normas operativas de cierre y lanzamiento

Estas cinco normas implementan la ficha `FICHA_WOT-2026-393b` y sus lentes aprobadas;
las fuentes de ejecucion se citan donde corresponde.

1. La suite canonica solo se lanza cuando el cierre haya verificado L1 y PS en verde,
   segun `scripts/flight/close_pipeline.py` y `AGENTS.md`. Una excepcion requiere una
   autorizacion escrita del usuario (P3).
2. Cualquier proceso largo cuyo ETA supere el limite de su mecanismo de ejecucion no
   se lanza como tarea de fondo del arnes. El tope de 2 h y el patron de lanzamiento
   de la seccion anterior se generalizan: lanzalo desprendido con una vigia externa y
   conserva el comando de lanzamiento.
3. Si un test pasa aislado y falla en la suite, tratalo como posible fuga de estado:
   antes de relanzar la suite completa, biseca por pares formados por el test
   sospechoso previo y el test afectado, y registra el resultado de cada par.
4. Entre la congelacion del worktree de suite y la suite final no ejecutes ningun
   focal, incluido un `-k`, porque pisa `last-run.json`; consulta
   `scripts/pre_handoff_guard.py:1073` para la condicion de aceptacion.
5. Si la evidencia no permite medir por que murio un proceso, declara la causa de
   muerte como indeterminada y no inventes una causa.
