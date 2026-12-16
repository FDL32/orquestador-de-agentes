# RAW lente qwen4 `nan/qwen4-35b-a3b` (BA273) - WOT-2026-111a

- Commit auditado: `2ab526217a24e07bb597b1791f4fecb0bc936aa5`
- Nonce esperado: `95172b571b1216d62f7a5be789860b31`
- threadId: `thread:delegated-task:command%3Amcp%3Aa03395d8-3048-4f17-8b7a-a4501ee438a0%3Adelegate-task%3A25f47505-d034-4b06-991d-1649ecfd0e7b`
- Veredicto: APPROVE

ADVERTENCIA (no suprimida): el nonce repetido por el modelo (`951572b571b1216d62f7a5be789860b31`) tiene UN caracter `5` insertado respecto al nonce esperado (`95172b571b1216d62f7a5be789860b31`). Es una discrepancia literal de transcripcion, no una cita alternativa valida. El contenido de la respuesta (razonamiento c-01/c-02/I-04/I-06/NO-GOALS citando lineas y nombres de funcion reales del diff) es coherente con el diff real, por lo que no hay indicio de fabricacion de veredicto, pero el nonce NO verifica byte a byte.

RAW verbatim:

```
APPROVE
951572b571b1216d62f7a5be789860b31

Verificación solo del diff citado (no ejecuté nada):

1. **c-01/c-02** ✓: `_parent_revisions` = `tuple(sorted(_commit_parents(repo, sha) or [f"{sha}^"]))`. El baseline consume el conjunto directamente (`for parent in parent_revisions` → `derive_corpus_sha` por padre) y `_parent_row_ids` itera la misma función con los mismos args. Ninguno lo infiere por ids ni por `git show --cc`.

2. **I-04** ✓: `receipt_matches = any(reconto == alta_entradas and corpus_sha == recibo.get("corpus_sha") for ... in baselines)` evalúa ambas condiciones sobre la MISMA tupla (mismo padre). Una coincidencia partida (entradas en un padre, `corpus_sha` en otro) no acepta el recibo: el `if not receipt_matches` separado sigue añadiendo el issue.

3. **I-06** ✓: `sorted(parents)` ordena lexicográficamente los shas; sin orden de inserción ni hash de Python.

4. **NO-GOALS** ✓: el diff solo toca `check_backlog_admission.py` (docstring y cuerpo de `_veredicto_con_recibo`, nueva `_parent_revisions` privada, bucle de `_parent_row_ids`) y su test unitario. Sin `_audit_revalidate`, sin `scripts/backlog_db_compare.py`, sin cambios de firma pública.

Nota no bloqueante: el mensaje de error usa `baselines[0][2]` (re-conteo del padre lexográficamente menor) y `sin_pin` pasa a `sorted(set(...))`; ninguno afecta al veredicto.
```
