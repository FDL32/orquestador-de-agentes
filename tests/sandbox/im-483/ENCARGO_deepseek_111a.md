# Encargo P34 implementacion (verificador) - deepseek `nan/deepseek-v4-flash` (BA256) - WOT-2026-111a

NONCE literal (repitelo en tu respuesta, primera linea tras el veredicto): `95172b571b1216d62f7a5be789860b31`

Commit congelado a revisar: `2ab526217a24e07bb597b1791f4fecb0bc936aa5` (rama `implantador/111a-20261209`), diff contra BASE `79b19046` (parent unico).

FICHEROS A LEER (SOLO LECTURA; no ejecutes comandos):
- `tests/sandbox/im-483/diff_111a_79b19046_2ab52621.patch` (diff literal completo del commit: `scripts/check_backlog_admission.py` + `tests/unit/test_check_backlog_admission.py`)
- `FICHA_WOT-2026-111a.md` en `.agent/collaboration/` del workspace destino (secciones 2, 3 y 4: mecanismo, invariantes I-01..I-06, matriz c-01..c-06)

ACCESO AL BACKLOG: no.

TAREA: verifica, SOLO sobre el diff citado, el mismo contrato que audita el lector pero desde el angulo verificador:
1. **c-03 (mutacion)**: razona si revertir `_parent_revisions(repo, sha)` a `[f"{sha}^"]` dentro de `_veredicto_con_recibo` reproduciria el fallo original (re-conteo/`corpus_sha` solo contra el primer padre); el test nuevo `test_merge_corpus_baseline_and_parent_ids_use_same_parent_revisions` debe fallar ante esa mutacion por construccion del espia (`_commit_parents` mockeado a 2 padres, `derive_corpus_sha`/`rev_content` espiados).
2. **c-04 (control negativo real)**: confirma que una concurrencia REAL (mismo id re-admitido con recibo valido en otro padre pero SIN recibo propio en el commit auditado) sigue devolviendo `SIN_RECIBO`/`ALTA_CONCURRENTE`/`RECIBO_INCOHERENTE` tras el cambio, es decir que el fix no amplia el conjunto de padres aceptados hasta el punto de tragarse una concurrencia real.
3. **Asimetria original**: confirma que `_parent_row_ids` (linea ~1655) y el baseline del corpus en `_veredicto_con_recibo` (linea ~1558-1575) consumen AHORA la misma funcion `_parent_revisions`, cerrando la asimetria descrita en la ficha Seccion 1 (punto 3).
4. **Mensaje de error**: en el `issues.append` de re-conteo, el mensaje usa `baselines[0][2]` (primer padre) solo para el texto de diagnostico; confirma que la condicion de fallo real (`not any(...)`) SI recorre todos los padres y no solo el primero.

RESPUESTA ACOTADA: primera linea `APPROVE` o `CHANGES` o `NO VERIFICABLE`. Si `CHANGES`, cada hallazgo con `fichero:linea` exacto. No afirmes haber ejecutado nada; solo lectura y razonamiento sobre el texto citado. Tope 200 palabras.
