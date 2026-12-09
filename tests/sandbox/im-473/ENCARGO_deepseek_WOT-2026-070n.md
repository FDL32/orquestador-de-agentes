# Encargo P34 revision 2 (verificador) - deepseek `nan/deepseek-v4-flash` (BA256) - WOT-2026-070n

NONCE literal (repitelo en tu respuesta, primera linea tras el veredicto): `b5700efc24463120e4e1daa2832b3161`
loop-id: `UNI-2`

Commit congelado a revisar: `45e7421d92aec4d5fac673d8600507bbbe2811b1` (rama `implantador/070n-20261209`), diff contra BASE `e05c54ec`.

FICHEROS A LEER (SOLO LECTURA; no ejecutes comandos):
- `scripts/check_distribution_agnostic.py`
- `scripts/distribution_agnostic_policy.yaml`
- `tests/unit/test_check_distribution_agnostic.py`
- `tests/sandbox/im-473/diff_070n_e05c54ec_45e7421d.patch`
- `tests/sandbox/im-473/mutants_070n.py` (script de mutantes desechables, ya ejecutado por el revisor de la celda; lee el CODIGO, no lo ejecutes)
- `FICHA_WOT-2026-070n.md` en `.agent/collaboration/` del workspace destino (secciones 5 y 8; quien te lanza te da la ruta exacta de su sesion)

ACCESO AL BACKLOG: no.

TAREA: eres el VERIFICADOR (segunda lectura independiente del lector/triador). Revisa criticamente, SOLO por lectura de los ficheros citados:
1. **Mutantes A/B/C** (ya ejecutados y reportados como matados por el revisor humano; tu trabajo es auditar el RAZONAMIENTO del script `mutants_070n.py`, no repetir la ejecucion): el mutante A/B monkeypatchea `cda.build_tests_denominator` a `lambda root: ([], None)` para simular "quitar tests/ del denominador" -- verifica que esto REALMENTE deja de leer `tests/` (revisa `audit()` en `check_distribution_agnostic.py`: la variable `files` se recalcula como `sorted(set(files).union(tests_files))`, y si `tests_files` queda vacio el fixture plantado bajo `tests/` deja de estar en el denominador). El mutante C edita la linea eximida (`alice`->`bob` con una linea nueva insertada antes) y espera `STALE` + nueva fuga sin eximir: verifica que `partition_hits`/`stale_allowlist` en el script realmente comparan por TEXTO exacto, no por numero de linea, para que el razonamiento del mutante sea valido.
2. **Censo allowlist**: `distribution_agnostic_policy.yaml` declara 183 entradas totales (181 bajo `tests/`); de esas, 168 llevan `reason` con el texto "deuda declarada" (hardcode preexistente en fixture/test, limpieza propuesta como follow-up) y 13 son meta-mencion legitima (mayoria en `test_check_distribution_agnostic.py`, que necesita citar los patrones para documentarlos/testearlos). Verifica por muestreo (al menos 5 entradas de cada grupo) que el `reason` declarado corresponde al contenido real del `match` citado, y que ninguna entrada de "deuda declarada" es en realidad una exencion de directorio disfrazada.
3. **FLT**: confirma que el diff solo toca `scripts/check_distribution_agnostic.py`, `scripts/distribution_agnostic_policy.yaml` y `tests/unit/test_check_distribution_agnostic.py` (ningun fichero fuera de esos 3; `MANIFEST.distribute` queda sin cambios, correcto segun la ficha).
4. **Latencia**: el revisor midio delta real ~0.14s (1 `git ls-files -- tests` + lectura de 646 ficheros extra), muy por debajo del umbral de ~2s del AUTORIZA; no se opto por optimizar. Juzga si esa decision es razonable dado el codigo que lees (¿hay algo en el diff que sugiera un coste oculto mayor, p.ej. recompilar un regex por fichero en un bucle?).

RESPUESTA ACOTADA: primera linea `APPROVE` o `CHANGES` o `NO VERIFICABLE`. Si `CHANGES`, cada hallazgo con `fichero:linea` exacto. No afirmes haber ejecutado nada. Tope 200 palabras.
