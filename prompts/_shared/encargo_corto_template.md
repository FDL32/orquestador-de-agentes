# Encargo corto a lentes/V1

ROL DESTINATARIO: <rol destinatario>
Para un encargo a Builder o Revisor, remite a `prompts/builder_invocation_contract.md`;
ese contrato gobierna la invocación y el cierre, sin duplicar aquí su prosa normativa.

FICHEROS A LEER: Lista exacta de rutas (absolutas o relativas al root que declara esta plantilla); nunca "la carpeta X" sin enumerar los ficheros uno a uno.
ACCESO AL BACKLOG: Responde `si` + ruta exacta al backlog, o `no`.
TAREA: Una frase que describa una tarea concreta, sin ambigüedad de alcance.
RESPUESTA ACOTADA: Vocabulario cerrado: `SI` / `NO` / `NO VERIFICABLE`. Tope: 200 palabras.
El Inicio/Fin UTC lo estampa siempre quien despacha la lente, mediante `date -u`, nunca la propia lente.
SOLO LECTURA: no ejecutes `agent_controller.py` con ninguna opcion (tampoco `--mark-ready` ni `--validate`) ni ningun guion de cierre, integracion o registro; lo unico que escribes es tu informe.
LECTURA LARGA: si el encargo trae más de una pieza, o pide cotejar cifras, se responde por partes. La lente crea el informe en cuanto acaba la primera, con `VEREDICTO: SIN TERMINAR` en la primera línea; añade el apartado de cada pieza antes de pensar la siguiente, y lo último que hace es cambiar esa línea por su veredicto. Un informe que sigue en SIN TERMINAR no cuenta.
TURNO SIN INFORME: pasa a menudo, porque la lente lo piensa todo de una vez y su respuesta se corta. No se relanza ni se le manda releer: un mensaje en el mismo hilo, «No vuelvas a leer ni a analizar: ya lo tienes pensado. Crea AHORA <ruta del informe>, en una sola escritura, con la forma del encargo».
TAMAÑO: ningún fichero de más de 45 KB. OpenCode corta la lectura a los 50 KB; parte el paquete en varios ficheros y nómbralos todos.

Ejemplo de uso: completa las cuatro claves antes de enviar el encargo y conserva las rutas tal como fueron declaradas.

## Formato de respuesta lens-answer/v1

CUÁNDO: copia este apartado en todo encargo de lente cuya respuesta se vaya a registrar con `record_t3_lens.py record` (sección 4.1 de `docs/protocol/sistema_agnostico_celdas_y_lentes.md`). En `loop-round` con commit y nonce, salvo `exploracion` (`prompts/ensemble_loop.md`, sección 3.6, punto 5), no se copia: lo añade la orden y saldría dos veces. Con `ensemble_dispatch.py run` no hay encargo: si el pipeline declara `lens_output_filter`, quien prepara el material lo añade ahí, porque el filtro se aplica al challenger desde la ronda 1. En los demás casos no se copia.
QUIÉN MANDA: el filtro. Esto es un ejemplo, no otra definición.
RESPUESTA ACOTADA sigue vigente: la primera línea es `SI`, `NO` o `NO VERIFICABLE`. Si el encargo pide `VEREDICTO:` (LECTURA LARGA o lo que se registra con `record`), la primera línea es la del veredicto y no `SI`/`NO`. Debajo van la objeción y la cita, dentro del mismo tope de palabras.
OBJECIÓN: empieza por `Incorrecto:` y di qué has releído y qué falla. Si no tienes objeción, no la inventes: `scripts/filter_lens_output.py` pasado a mano o el filtro `lens_output_filter` de `run` descartará la respuesta; en `record` y `loop-round`, un `APPROVE` sin objeción vale igual y lleva también su cita.
CITA: `path` relativo a la raíz del repo, `line` con un solo número y `quote` copiado carácter a carácter de esa línea, con sus tildes y sin comillas ni acentos graves añadidos.
RIESGO RESIDUAL: el filtro comprueba que la cita existe, no que demuestre la objeción. Una cita real con una premisa falsa pasa; eso lo comprueba quien adjudica.

Ejemplo, para la tarea «¿Deja esta plantilla libre la extensión de la respuesta?». Aquí el fichero juzgado es esta misma plantilla, y por eso el ejemplo la cita; en tu respuesta, cita el que juzgas tú. Las vallas de cuatro acentos no son parte de la respuesta.

````text
NO

Incorrecto: releída la línea citada, la extensión no queda libre; la plantilla fija un tope.

```cite
path: prompts/_shared/encargo_corto_template.md
line: 10
quote: Tope: 200 palabras.
```
````
