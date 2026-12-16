# RAW lente MiMo `nan/mimo-v2.6-flash` (BA257) - WOT-2026-111a (pasada de paquete)

- Commit auditado: `2ab526217a24e07bb597b1791f4fecb0bc936aa5`
- Nonce esperado: `95172b571b1216d62f7a5be789860b31`
- threadId: `thread:delegated-task:command%3Amcp%3Aa03395d8-3048-4f17-8b7a-a4501ee438a0%3Adelegate-task%3A14ace3be-0579-4f28-8176-783b5dd6cfc1`
- Veredicto: APPROVE
- Nonce verificado: coincide literal con el esperado.

RAW verbatim:

```
APPROVE
95172b571b1216d62f7a5be789860b31

I-05: con un solo padre `_parent_revisions` devuelve `(p,)` y conserva el fallback `sha^`; `baselines` tiene un elemento, así que re-conteo y `corpus_sha` equivalen a las comprobaciones previas (mismo veredicto, mensaje idéntico vía `baselines[0][2]`). `sin_pin` pasa a unión ordenada sin duplicados: mismo conjunto que antes, solo orden.

FLT: el diff solo cita `scripts/check_backlog_admission.py` y `tests/unit/test_check_backlog_admission.py`.

Legibilidad: `receipt_matches` (coincidencia conjunta entrada+sha en un mismo padre) queda documentada en el docstring; `baselines` se lee bien en su comprensión. Ambigüedad menor no documentada: la unión multipadre de `sin_pin` no se describe en ningún docstring añadido.

Docstrings: exactos, sin prometer de más; Before/During/After de `_parent_revisions` coincide con el código (orden lexicográfico, mismo conjunto para baseline e ids, sin dependencia de `PYTHONHASHSEED`).
```
