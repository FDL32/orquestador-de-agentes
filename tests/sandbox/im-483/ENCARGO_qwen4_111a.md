# Encargo P34 implementacion (lector) - qwen4 `nan/qwen4-35b-a3b` (BA273) - WOT-2026-111a

NONCE literal (repitelo en tu respuesta, primera linea tras el veredicto): `95172b571b1216d62f7a5be789860b31`

Commit congelado a revisar: `2ab526217a24e07bb597b1791f4fecb0bc936aa5` (rama `implantador/111a-20261209`), diff contra BASE `79b19046` (parent unico).

FICHEROS A LEER (SOLO LECTURA; no ejecutes comandos):
- `tests/sandbox/im-483/diff_111a_79b19046_2ab52621.patch` (diff literal completo del commit: `scripts/check_backlog_admission.py` + `tests/unit/test_check_backlog_admission.py`)
- `FICHA_WOT-2026-111a.md` en `.agent/collaboration/` del workspace destino (secciones 2, 3 y 4: mecanismo, invariantes I-01..I-06, matriz c-01..c-06)

ACCESO AL BACKLOG: no.

TAREA: verifica, SOLO sobre el diff citado, si el cambio cumple la matriz de la ficha:
1. **c-01/c-02**: `_parent_revisions()` reune y ordena deterministicamente TODOS los padres (`_commit_parents` o fallback `f"{sha}^"`); confirma que tanto el baseline del corpus (`derive_corpus_sha` por cada padre) como `_parent_row_ids` consumen exactamente esa misma funcion/conjunto, sin que ninguno de los dos infiera el conjunto por otra via (ids, `git show --cc`).
2. **I-04 (control negativo)**: confirma que el recibo solo se acepta (`receipt_matches`) si entradas Y `corpus_sha` coinciden JUNTOS contra el MISMO padre (no por separado contra padres distintos); si el codigo aceptara entradas de un padre y `corpus_sha` de otro padre distinto, eso rompe el control negativo y debe senalarse como CHANGES.
3. **I-06 (determinismo)**: confirma que `_parent_revisions` ordena con `sorted()` sobre los shas (no por insercion/orden de Git, no por hash de objeto Python), por lo que el resultado no depende de `PYTHONHASHSEED`.
4. **NO-GOALS**: confirma que el diff no toca `_audit_revalidate`, `scripts/backlog_db_compare.py` ni la firma publica de `derive_corpus_sha`/`_commit_parents`/`_parent_row_ids` (solo su cuerpo interno).

RESPUESTA ACOTADA: primera linea `APPROVE` o `CHANGES` o `NO VERIFICABLE`. Si `CHANGES`, cada hallazgo con `fichero:linea` exacto. No afirmes haber ejecutado nada; solo lectura y razonamiento sobre el texto citado. Tope 200 palabras.
