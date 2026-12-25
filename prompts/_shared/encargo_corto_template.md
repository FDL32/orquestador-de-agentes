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

Ejemplo de uso: completa las cuatro claves antes de enviar el encargo y conserva las rutas tal como fueron declaradas.
