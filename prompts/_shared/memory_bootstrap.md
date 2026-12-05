# Mecanismo de carga de memoria (WOT-2026-058c)

<!-- contract_id: T-058C-001 / WOT-2026-058c -->

## Por que este doc existe

Las superficies gobernantes (prompts, skills, rules) no cargan memoria por si
mismas. Este fichero es la UNICA fuente del mecanismo de carga, centralizado
una sola vez para evitar que el contrato se replique N veces (la divergencia
ya costo en el pasado: obs-stable-finding-volatile-method).

## Comandos canonicos

```bash
# Cargar indice de memoria (paso 0-ante de cualquier sesion):
python <MOTOR_ROOT>/scripts/memory_context.py --bootstrap

# Expansion dirigida -- obligatoria antes de medir o disenar:
python <MOTOR_ROOT>/scripts/memory_context.py --recall --query "<termino>" --limit 10
python <MOTOR_ROOT>/scripts/memory_context.py --recall --id obs-<slug>
python <MOTOR_ROOT>/scripts/memory_context.py --families
python <MOTOR_ROOT>/scripts/memory_context.py --family <dominio> --page 1
```

`--recall --id` es fail-closed: si el slug no existe, devuelve error.

## Regla del indice

El indice que devuelve `--bootstrap` (y que el hook `SessionStart` inyecta en
Claude Code) es un bloque delimitado y ACOTADO: cada linea es un TITULAR con su
`id`, y el pie cuenta las lecciones omitidas. La leccion completa se expande con
`--recall --id obs-<slug>`; el corpus entero, con `--full`. Un backend sin hook
que no vea ese bloque en su contexto debe ejecutar `--bootstrap`: la
comprobacion por presencia ES su detector de entrega.

## Profundizacion vertical por FAMILIA (domain, WOT-2026-096a)

El `memory_profile.md` (L3) que `--bootstrap` incluye trae, ademas del
contador por domain, una seccion `## Family Summaries` con un resumen corto
(top-2 por `confidence`/recencia) de CADA domain con >=1 observacion -- el
eje de "de que TEMA quiero profundizar" (ortogonal al eje de profundidad
L0/L1/L2). Esa seccion es un INDICE, no el desglose completo.

En el indice de arranque, el bloque local de `Family Summaries` se recorta a
800 caracteres (`_LOCAL_SUBCAP_CHARS`, `bus/memory_loader.py:811`) para mantener
acotado el paquete. Usa `--family` para profundizar en una familia sin ese recorte.

Para profundizar verticalmente en un domain concreto, usa el comando real
`python <MOTOR_ROOT>/scripts/memory_context.py --family <dominio> --page N`.
`--families` muestra todas las familias, sus conteos y el comando para entrar
en cada una; una familia grande se recorre pagina a pagina sin capar su
cardinalidad. La cadena completa es: mapa de familias (`--families`) ->
pagina del domain (`--family <dominio> --page N`) -> observacion cruda
individual (`--recall --id obs-<slug>` o `--recall --query <topic>` cuando no
hay id).

## Cuando ejecutar

Al arrancar sesion (Paso 0-ante) y por GRUPO de trabajo, no solo al inicio.
El hook `SessionStart` ya inyecta el indice al abrir sesion en backends que
lo soportan; si el backend no dispara hooks, ejecutar `--bootstrap` manualmente.
