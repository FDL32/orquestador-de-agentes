# Encargo P34 revision 1 (lector/triador) - qwen4 `nan/qwen4-35b-a3b` (BA273) - WOT-2026-070n

NONCE literal (repitelo en tu respuesta, primera linea tras el veredicto): `b5700efc24463120e4e1daa2832b3161`
loop-id: `UNI-2`

Commit congelado a revisar: `45e7421d92aec4d5fac673d8600507bbbe2811b1` (rama `implantador/070n-20261209`), diff contra BASE `e05c54ec`.

FICHEROS A LEER (todas rutas absolutas o relativas a la raiz de tu worktree, SOLO LECTURA; no ejecutes comandos):
- `scripts/check_distribution_agnostic.py`
- `scripts/distribution_agnostic_policy.yaml`
- `tests/unit/test_check_distribution_agnostic.py`
- `tests/sandbox/im-473/diff_070n_e05c54ec_45e7421d.patch` (diff literal de `check_distribution_agnostic.py` y `test_check_distribution_agnostic.py` entre BASE y el commit congelado; el `.yaml` se audita leyendo el fichero completo de arriba, no por diff)
- `FICHA_WOT-2026-070n.md` en `.agent/collaboration/` del workspace destino (ficha, cuerpo sha12 `1cdf693b0eda`; secciones 1, 2 y 5 son las relevantes: objetivo/alcance y la matriz DoD a/b/c; quien te lanza te da la ruta exacta de su sesion)

ACCESO AL BACKLOG: no.

TAREA: verifica, SOLO sobre el diff y los ficheros citados, los 3 puntos de la matriz DoD de la ficha (Seccion 5):
1. **(a) 0 hits sin exencion declarada bajo `tests/`**: confirma que `distribution_agnostic_policy.yaml` NO contiene ninguna entrada `file:` con valor `tests/` ni con patron glob de directorio (`tests/**`, `tests/*`); cada exencion debe ser un `file` concreto + `match` de TEXTO exacto de una linea, nunca un directorio completo.
2. **(b) guard cableado que publica su denominador**: confirma que `check_distribution_agnostic.py` tiene una funcion (`build_tests_denominator`) que corre `git ls-files -- tests` de forma independiente del `MANIFEST.distribute`, que `audit()` publica una linea `"[dist-agnostic] tests/: N ficheros versionados auditados"`, y que el propio fichero `tests/unit/test_check_distribution_agnostic.py` queda eximido por coincidencias de TEXTO exacto (no por exclusion de directorio).
3. **(c) scope como invariante**: confirma que `distribution_agnostic_policy.yaml` declara en un comentario el scope de `tests/` con la palabra "invariante" (no un numero de lineas o ficheros fijo como criterio).

Presta atencion especial a: si `partition_hits`/`stale_allowlist` siguen exigiendo coincidencia EXACTA (file, needle, texto) para eximir -- una entrada cuya linea cambie debe quedar STALE y fallar, nunca seguir eximiendo por posicion.

RESPUESTA ACOTADA: primera linea `APPROVE` o `CHANGES` o `NO VERIFICABLE`. Si `CHANGES`, cada hallazgo con `fichero:linea` exacto. No afirmes haber ejecutado nada; solo lectura y razonamiento sobre el texto citado. Tope 200 palabras.
