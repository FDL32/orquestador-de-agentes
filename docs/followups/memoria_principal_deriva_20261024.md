# Informe WOT-2026-271 - deriva de la memoria L1 del checkout principal

## 1. Contexto y defecto

El re-medido del runtime del checkout principal dio `rc=1`, `16 errores` y `356 lineas` en `validate_observations.py --strict`; `MEMORY.md` tenia mtime `2026-07-07T23:18:08Z` (equivalente al 2026-07-08 local). El principal no es fuente de contrato (obs-principal-detached-no-es-fuente-de-contrato): este informe mide su runtime, no lo eleva a autoridad.

El defecto afecta entradas sin el esquema exigido y entradas canonicas sin identidad estable. No se muta el runtime del principal en este ticket.

## 2. n-01: entradas invalidas

| linea | id | campos que faltan | escritor probable | gemelo valido en archive |
|---:|---|---|---|---|
| 161 | (sin campo `id`; esquema legacy) | `domain`, `confidence`, `applies_to`, `source_ticket` | backend kilo, session_id `kilo-L9701-cierre`, source `manager_review_L9701` (2026-09-09) | NINGUNO |
| 162 | (sin campo `id`; esquema legacy) | `domain`, `confidence`, `applies_to`, `source_ticket` | idem 161 | NINGUNO |
| 163 | (sin campo `id`; esquema legacy) | `domain`, `confidence`, `applies_to`, `source_ticket` | idem 161 | NINGUNO |
| 353 | `obs-trio-protocol-per-ticket-subagents` | `source_ticket` | source `session-2026-10-13-vuelo-impl` | NINGUNO |
| 354 | `obs-claude-cli-timeout-bundle-size` | `source_ticket` | source `session-2026-10-13-vuelo-impl` | NINGUNO |
| 355 | `obs-trio-protocol-per-ticket-subagents` | `source_ticket` | idem 353; linea 353 == linea 355 byte a byte | NINGUNO |
| 356 | `obs-claude-cli-timeout-bundle-size` | `source_ticket` | idem 354; linea 354 == linea 356 byte a byte | NINGUNO |

## 3. n-02: propuesta por entrada y reparacion

Las siete entradas requieren DEC para `source_ticket` y, en las lineas 161-163, para todos los campos ausentes. No hay fuente versionada que pruebe valores concretos; no se inventan valores ni placeholders como si fueran contrato.

Para el par byte-identico 353/355 y el par 354/356, propuesta adicional: resolver primero la deduplicacion mediante `memory_consolidate.py --dry-run` antes de decidir `source_ticket`. En la copia, la salida literal fue: `Loaded 356 entries from <...> -> After noise filter: 106 entries (250 dropped) -> After dedupe: 104 entries (2 removed) -> Recent: 0, Archivable: 104`. Si ninguna fuente versionada lo prueba tras la deduplicacion, sigue "requiere DEC".

Los comandos siguientes son propuestas exactas y NO EJECUTADOS sobre el principal:

1. Backup: `Copy-Item "<principal>/.agent/runtime/memory/observations.jsonl" "<principal>/.agent/runtime/memory/observations.jsonl.bak.<timestamp>"`
2. Edicion manual de las siete lineas: anadir campos ausentes; `source_ticket` solo si la DEC lo resuelve, nunca inventado.
3. Validacion: `python scripts/validate_observations.py --strict --file <principal>/.agent/runtime/memory/observations.jsonl` (esperar `rc=0`).
4. Consolidacion: `AGENT_PROJECT_ROOT=<principal> python scripts/memory_consolidate.py --apply` (solo tras OK humano explicito y backup confirmado).
5. Salud: `python scripts/check_memory_health.py --project-root <principal> --motor-root <motor>` (confirmar ausencia de WARN de drift).

No se ejecutaron `memory_consolidate.py --apply` ni estos comandos de reparacion.

## 4. Re-conteo de "ids duplicados"

Evidencia fechada 2026-12-09, no criterio.

| medicion | comando exacto | resultado literal |
|---|---|---|
| id literal distinto | `python -c "import json; lines=[l for l in open(r'<principal>/.agent/runtime/memory/observations.jsonl',encoding='utf-8') if l.strip()]; ids=[json.loads(l).get('id') for l in lines]; print(len(lines), sum(1 for i in ids if i is None), len(set(i for i in ids if i)))"` | `356 lineas; 322 sin campo id; 32 ids distintos entre las 34 con-id` |
| byte-identico | `python -c "import collections; lines=[l.rstrip() for l in open(r'<principal>/.agent/runtime/memory/observations.jsonl',encoding='utf-8') if l.strip()]; c=collections.Counter(lines); print(sum(1 for v in c.values() if v>1), sum(v for v in c.values() if v>1))"` | `5 grupos, 10 lineas` |
| `dedup_key()` real | `python -c "import json,sys; sys.path.insert(0,'.'); from bus.portable_memory_archive import dedup_key; lines=[l for l in open(r'<principal>/.agent/runtime/memory/observations.jsonl',encoding='utf-8') if l.strip()]; keys=[dedup_key(json.loads(l)) for l in lines]; import collections; c=collections.Counter(keys); print(len(c), sum(1 for v in c.values() if v>1), sum(v for v in c.values() if v>1))"` | `350 claves distintas, 6 grupos, 12 lineas` |
| consolidacion | `AGENT_PROJECT_ROOT=<sandbox> python scripts/memory_consolidate.py --dry-run --verbose` (sobre COPIA de `observations.jsonl`, nunca sobre el principal) | `Loaded 356 entries -> After noise filter: 106 (250 dropped) -> After dedupe: 104 (2 removed) -> Recent: 0, Archivable: 104` |
| live vs archive | `python -c "import json,glob,sys; sys.path.insert(0,'.'); from bus.portable_memory_archive import dedup_key; archive_keys={dedup_key(json.loads(r)) for p in glob.glob(r'<principal>/.agent/runtime/memory/archive/observations.*.jsonl') for r in open(p,encoding='utf-8') if r.strip()}; lines=[l for l in open(r'<principal>/.agent/runtime/memory/observations.jsonl',encoding='utf-8') if l.strip()]; print(sum(1 for l in lines if dedup_key(json.loads(l)) in archive_keys))"` | `71 de 356 ya tienen gemelo en archive (504 entradas, 419 claves distintas en archive)` |
| `record_key` | `python -c "import json,sys; sys.path.insert(0,'.'); from bus.portable_memory_archive import record_key; import collections; lines=[l for l in open(r'<principal>/.agent/runtime/memory/observations.jsonl',encoding='utf-8') if l.strip()]; keys=[record_key(json.loads(l)) for l in lines]; c=collections.Counter(keys); print(sum(1 for v in c.values() if v>1), sum(v for v in c.values() if v>1))"` | `256 lineas en 4 grupos (clave ruidosa: agrupa por topic+source_ticket=None, NO recomendada como definicion del informe)` |

"323 ids duplicados" de la ficha original es NO REPRODUCIBLE con los mecanismos reales auditados hoy. HIPOTESIS, no hecho: pudo confundirse con las 322 lineas sin campo `id`.

## 5. Censo por esquema

Evidencia fechada 2026-12-09, no criterio:

- 250 hook-telemetry.
- 103 domain-based: 34 con `id` y 69 sin `id`; 99 con `source_ticket` y 4 sin.
- 3 legacy-roto: lineas 161-163.
- 0 category.

La deriva real es mayor que los 16 errores de `--strict`: hay 69 entradas canonicas sin `id` estable. No se propone reparacion masiva; queda para la DEC de la barrera del escritor.

## 6. n-03: instancias y barrera

Hay 3 instancias de la clase:

1. WOT-2026-016j, motor, completed: drift de schema y `source_ticket` ausente; resuelto el 2026-07-01.
2. WOT-2026-104o, destino, completed: 3 entradas sin `source_ticket`, resueltas mediante gemelo en archive; es el unico caso con gemelo real.
3. WOT-2026-271, principal: 7 entradas invalidas, sin gemelo en archive.

La diferencia clave de esta instancia frente a 104o es la ausencia de gemelo valido. Se propone para una DEC posterior una barrera en el escritor que exija `id` + `domain` + `source_ticket` antes de aceptar una entrada. No se implementa ahora porque la DEC de la barrera sigue pendiente.

## 7. n-04: decision humana

- OK humano para mutar runtime del principal: PENDIENTE DEL USUARIO.
- DEC de la barrera del escritor: PENDIENTE DEL USUARIO.

Estas son las dos unicas decisiones abiertas. Sin ese OK, el informe es solo lectura.
