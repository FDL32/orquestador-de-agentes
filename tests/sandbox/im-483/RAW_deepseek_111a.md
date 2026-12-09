# RAW lente deepseek `nan/deepseek-v4-flash` (BA256) - WOT-2026-111a

- Commit auditado: `2ab526217a24e07bb597b1791f4fecb0bc936aa5`
- Nonce esperado: `95172b571b1216d62f7a5be789860b31`
- threadId: `thread:delegated-task:command%3Amcp%3Aa03395d8-3048-4f17-8b7a-a4501ee438a0%3Adelegate-task%3A4ee3dedf-d000-4fc6-b01a-df39938021e2`
- Veredicto: APPROVE
- Nonce verificado: coincide literal con el esperado.

RAW verbatim:

```
APPROVE
95172b571b1216d62f7a5be789860b31

1. **c-03**: con la mutacion, `_veredicto_con_recibo` llamaria a `derive_corpus_sha` con `f"{sha}^"` y el espia registraria `"merge-sha^"`; `set(corpus_revisions) == set(parents)` rompe (rojo por construccion). Idem si muta `_parent_revisions`, porque ambos caminos estan espiados.

2. **c-04**: el match es una conjuncion (`reconto==alta_entradas and corpus_sha==recibo["corpus_sha"]`) contra UN mismo padre. Una concurrencia real implica que el otro padre tiene el id (conteo = declaradas+1 y corpus distinto), asi que no hay padre cuyo par coincida: sigue siendo SIN_RECIBO/ALTA_CONCURRENTE/RECIBO_INCOHERENTE. No se puede fabricar RECIBO_COHERENTE cruzando conteo de A con sha de B.

3. **Asimetria**: `_parent_row_ids` y el baseline consumen ahora `_parent_revisions` (mismo `_commit_parents or [sha^]`), cerrada.

4. **Mensaje**: el fallo usa `not any(...)` sobre todos; `baselines[0][2]` es solo diagnostico (baselines nunca vacio por el fallback). `sorted()` garantiza I-06.

Nota no bloqueante: `sin_pin` ahora es union de padres (fail-closed) y no hay test explicito de I-04 en este diff.
```
