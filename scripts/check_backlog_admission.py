#!/usr/bin/env python3
"""Backlog admission guard (WOT-2026-054m): el PASO 0 cableado como barrera.

La norma PASO 0 de `prompts/_shared/finding_triage_protocol.md` exige barrer
antes de clasificar y declarar un recibo (superficies, entradas, vecinos).
Hasta este guard la norma era SOLO prosa (lineas 61-65 del protocolo). Este
modulo la enforcea en el unico punto mecanizable: el alta de un id NUEVO al
backlog del repo del alta.

Before (Pre-condiciones):
    - `--git-root` apunta a un repo git que TRACKA las superficies del backlog
      (repo del alta; en el closeout es el project_root del destino).
    - Modo rango (default): `--base`/`--head` o, por defecto, el rango
      `merge-base(origin/main, HEAD)..HEAD`. El staging NO es el rango.
    - El recibo del alta viaja en el MENSAJE del commit del alta (una linea
      `BACKLOG-ADMISSION-RECIBO: {json}` por candidato) o llega por
      `--recibo-file` (modo directo) / `--revalidate --recibo <file>`.

During (Proceso y Recursos):
    - `--motor-root` permite elegir un worktree del motor para auditar un rango;
      cuando se mide `repo_motor`, emite una línea `MOTOR MEDIDO:` con su árbol,
      HEAD y origen.
    - Extrae ids de las FILAS ANADIDAS del diff del rango (anclado a forma de
      fila `^+|`, nunca al id suelto) y declara ALTA solo si el id NO estaba
      en la UNION de cola viva + archive en la revision PADRE del commit
      (comparacion de conjuntos de ids; una consulta a la cola actual ya ve
      el id recien incorporado: prohibido usarla como referencia temporal).
    - CONTRASTA cada recibo (nunca lo cree): campos obligatorios, coherencia
      interna (suma de entradas por superficie == entradas_censadas),
      re-conteo externo sobre las superficies declaradas del repo del alta en
      la revision de referencia (`load_backlog_rows` para backlog/archive;
      lineas no vacias para memoria jsonl; fichas para inbox), huella
      `corpus_sha` re-derivada con el mismo algoritmo, `algoritmo`/`umbral`
      contra las constantes del contrato, propuesta semantica con ids,
      vecinos con forma. Los bytes se NORMALIZAN CRLF->LF antes de hashear
      (evita divergencia blob vs working tree por autocrlf).
    - Emite SOLO veredictos MECANICOS: SIN_RECIBO / RECIBO_INCOHERENTE /
      ALTA_CONCURRENTE / ID_EN_OTRA_RAMA (falla) y RECIBO_COHERENTE (pasa). NUNCA etiquetas
      semanticas: `DUPLICADO_DE`/`ABSORBE_A`/`VINCULADA_A` viajan como
      PROPUESTA del autor del recibo y su resolucion es humana.
    - Altas concurrentes (regla determinista, sin heuristicas): la segunda
      alta FALLA con ALTA_CONCURRENTE si reintroduce un id ya anadido por una
      alta anterior del rango, o si su corpus no re-deriva en su revision
      padre y una alta ANTERIOR toco una superficie declarada en su recibo.
    - Unicidad del id ENTRE ramas (WOT-2026-127b): cada id de ALTA se busca
      como FILA (celdas de ticket, nunca id suelto) en backlog y archive de
      todas las refs `refs/heads` y `refs/remotes` distintas de HEAD y de la
      rama propia (su upstream y su espejo remoto), sin red. Misma fila ->
      misma alta; fila distinta -> `ID_EN_OTRA_RAMA` (falla) salvo que el id
      ya existiera en el ancestro comun (mismo linaje: la ref contiene la alta
      o solo cambio de estado). Fail-open con AVISO si no se pueden leer las
      refs. LIMIT: no ve ramas sin publicar de otra maquina u otro clon.
    - `--revalidate` re-ejecuta el contraste contra el corpus ACTUAL (working
      tree): mismo sha -> 0; distinto -> 1 con instruccion de re-barrido.

After (Post-condiciones y Errores):
    - exit 0 = RECIBO_COHERENTE (incluye 0 altas en el rango); exit 1 = fallo
      mecanico (SIN_RECIBO / RECIBO_INCOHERENTE / ALTA_CONCURRENTE /
      ID_EN_OTRA_RAMA); exit 2 =
      medicion fallida (git/IO; mensaje con marcador, NUNCA veredicto).
    - El informe publica sus denominadores: rango, commits, superficies
      escaneadas, filas anadidas vistas, ids extraidos, altas detectadas,
      recibos encontrados y veredicto por alta. Read-only: este modulo no
      escribe nada (los temporales de materializacion viven en tempfile y se
      borran).
    - LIMITE DECLARADO (WOT-2026-231c): PRIMARY_SOURCE_CHECK protege el
      CIERRE DE SESION (`prepush_check.py --session-close`), no el `git push`
      directo; los productores no forman parte de este guard.
    - LIMITE DECLARADO (WOT-2026-231c): el disparador FLT normativo (b') es
      evadible por omision de la ruta en la ficha commiteada; no se amplia a
      toda alta sin `DECISION DE PROCESO:` ni FLT normativo.
    - `--check-ficha` valida el contrato estructural de `redactada_por` y
      `carril`, y censa tambien las carpetas de diseno; c-14 en el closeout
      lee la ficha desde el commit de alta, no desde el arbol.
    - LIMIT declarado (contrato T-054M-001 D3): las superficies FUERA del
      repo del alta (`repo: externo`) se DECLARAN en `corpus`, cuentan en la
      coherencia interna, pero NO se re-cuentan ni se pinean mecanicamente.

Schema del recibo (v1, una linea JSON tras el marcador):
    {"recibo_version": 1, "candidato_id": "WOT-2026-XXXXx",
     "candidato_contenido_sha": "<sha256 de la fila anadida, sin CR/LF>",
     "corpus": [{"path": "<rel>", "tipo": "backlog|archive|memoria|inbox",
                 "repo": "alta|externo", "entradas": N}, ...],
     "corpus_sha": "<sha256 canonico>", "entradas_censadas": N,
     "algoritmo": "backlog_db_compare", "umbral": 0.12,
     "veredicto_propuesta": {"tipo": "NUEVA|VINCULADA_A|DUPLICADO_DE|ABSORBE_A",
                             "ids": ["..."]},
     "vecinos": [{"id": "...", "score": 0.14}, ...]}
"""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path


_MOTOR_ROOT = Path(__file__).resolve().parent.parent
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

try:
    from scripts.backlog_db_compare import load_backlog_rows
    from scripts.check_process_decision_search import (
        _read_delivery_authority,
        _resolve_motor_root,
        check_artifact,
        has_decision_marker,
        has_primary_source_receipt,
    )
    from scripts.find_similar_signals import _split_row as _split_row_cells
except ImportError:  # pragma: no cover - ejecucion directa fuera del motor
    from backlog_db_compare import load_backlog_rows  # type: ignore[no-redef]
    from check_process_decision_search import (  # type: ignore[no-redef]
        _read_delivery_authority,
        _resolve_motor_root,
        check_artifact,
        has_decision_marker,
        has_primary_source_receipt,
    )
    from find_similar_signals import (  # type: ignore[no-redef]
        _split_row as _split_row_cells,
    )

RECIBO_MARKER = "BACKLOG-ADMISSION-RECIBO:"
ADMISION_RECIBO_KEY = "admision_recibo"
ADMISION_VEREDICTOS = frozenset({"conforme", "no_conforme"})
GIT_COMMAND_TIMEOUT_SECONDS = 30.0
MOTOR_MEDIDO_PREFIX = "MOTOR MEDIDO:"
_FICHA_CENSUS_PRUNED_DIR_NAMES = frozenset({".venv", ".git", "node_modules"})
_ADMISION_RECIBO_RE = re.compile(
    r"^admision_recibo: veredicto=(conforme|no_conforme) rc=(-?\d+) huella=([0-9a-f]{12})$"
)


def calcular_huella_admision(texto: str) -> str:
    """Calcula SHA-256[:12] del texto sin líneas de recibo.

    Before: ``texto`` contiene una ficha UTF-8, con cero o más recibos.
    During: elimina todas las líneas cuyo prefijo sea ``admision_recibo:``.
    After: devuelve la huella hexadecimal truncada.
    """
    limpio = "".join(
        linea
        for linea in texto.splitlines(keepends=True)
        if not linea.startswith(f"{ADMISION_RECIBO_KEY}:")
    )
    return hashlib.sha256(limpio.encode("utf-8")).hexdigest()[:12]


def persistir_admision_recibo(ficha_path: Path, veredicto: str, rc: int) -> str:
    """Reemite exactamente un recibo en la cabecera de una ficha.

    Before: ``ficha_path`` apunta a una ficha legible y el veredicto es válido.
    During: elimina recibos previos, calcula la huella e inserta la línea antes
        del primer encabezado ``##``.
    After: devuelve la huella persistida; propaga los errores de I/O.
    """
    if veredicto not in ADMISION_VEREDICTOS:
        raise ValueError(f"veredicto de admisión inválido: {veredicto}")
    texto = ficha_path.read_text(encoding="utf-8")
    lineas = [
        linea
        for linea in texto.splitlines(keepends=True)
        if not linea.startswith(f"{ADMISION_RECIBO_KEY}:")
    ]
    huella = calcular_huella_admision("".join(lineas))
    recibo = f"{ADMISION_RECIBO_KEY}: veredicto={veredicto} rc={rc} huella={huella}\n"
    indice = next(
        (i for i, linea in enumerate(lineas) if linea.startswith("##")), len(lineas)
    )
    lineas.insert(indice, recibo)
    ficha_path.write_text("".join(lineas), encoding="utf-8")
    return huella


def leer_admision_recibo(texto: str) -> tuple[str, int, str] | None:
    """Parsea el único recibo de admisión de una ficha.

    Before: ``texto`` es el contenido textual de una ficha.
    During: cuenta líneas de recibo y valida su formato exacto.
    After: devuelve veredicto, rc y huella, o ``None`` si falla.
    """
    lineas = [
        linea
        for linea in texto.splitlines()
        if linea.startswith(f"{ADMISION_RECIBO_KEY}:")
    ]
    if len(lineas) != 1:
        return None
    match = _ADMISION_RECIBO_RE.fullmatch(lineas[0])
    return (
        None if match is None else (match.group(1), int(match.group(2)), match.group(3))
    )


def admision_recibo_conforme(texto: str) -> bool:
    """Comprueba que el recibo es conforme y su huella sigue vigente.

    Before: ``texto`` puede contener una anotación de admisión.
    During: valida unicidad, veredicto, rc y huella contra el cuerpo sin recibo.
    After: devuelve ``True`` solo para un recibo conforme vigente.
    """
    recibo = leer_admision_recibo(texto)
    return bool(
        recibo is not None
        and recibo[0] == "conforme"
        and recibo[1] == 0
        and recibo[2] == calcular_huella_admision(texto)
    )


CORPUS_VERSION = "backlog-admission-corpus-v1"
# Literales del contrato T-054M-001 (requisito F2.3): los pinea un test.
ALGORITMO_REQUERIDO = "backlog_db_compare"
UMBRAL_REQUERIDO = 0.12
DEFAULT_BACKLOG = ".agent/collaboration/backlog.md"
DEFAULT_ARCHIVES = (".agent/collaboration/_archive/backlog_done.md",)

# Deuda declarada (WOT-2026-054m D7): el guard se introdujo (fea0ae9,
# 2026-09-15) pero su cableado a prepush_check --closeout-mode nunca paso
# cutoff_sha, asi que ninguna sesion ejecuto --session-close hasta que el
# gate se activo de verdad. La fusion de buzon 6d341ff (2026-09-23,
# "Bloque 5/8.bis") acumulo 56 altas sin recibo, ninguna revisable
# retroactivamente (los sobres origen ya se drenaron). Amnistiadas a
# WARN_GRANDFATHERED por este commit puntual, nunca por fecha: un cutoff
# temporal se movería solo con cada commit nuevo; un SHA concreto es un
# invariante fijo que no amnistia nada posterior (WOT-2026-024t: criterio
# invariante, no medicion que caduca). Verificado 2026-09-24: 56/56 altas
# de 6d341ff pasan a WARN_GRANDFATHERED; cualquier alta post-cutoff sin
# recibo real sigue fallando SIN_RECIBO (no relaja el gate para nada nuevo).
GRANDFATHER_CUTOFF_SHA_DEFAULT = "6d341ff3d40dfbeb468859f0ccba312f10f5f1cc"
# WOT-2026-161v: c-14 cutoff is the post-admission commit named by the ficha.
LENSES_CUTOFF_SHA = "3411db5f2fb130dcc39fd537eaefaf9370be6a10"
# WOT-2026-231c: commit HEAD del repo_destino medido justo antes de implementar.
PRIMARY_SOURCE_CUTOFF_SHA = "b64df7a007161d908e2e2834022e201917392719"
# WOT-2026-231u: corte por sha del destino. A las altas que descienden de el se
# les exige `revision_motor`. Lo fija la coordinadora antes del commit.
REVISION_MOTOR_CUTOFF_SHA = "1d7137016e4d0960c75c0332c1524ba7c51eef1a"
LENSES_VERDICTS = frozenset({"APPROVE"})
LENTES_TR_CONFORME = "LENTES_TR_CONFORME"
LENTES_TR_NO_CONFORME = "LENTES_TR_NO_CONFORME"
LENTES_TR_GRANDFATHERED = "LENTES_TR_GRANDFATHERED"
LENTES_TR_SIN_VEREDICTOS_MSG = "MEDICION_FALLIDA: ficha sin veredictos"
REDACTADA_POR_KEY = "redactada_por"
REDACTADA_POR_VALUES = ("tr", "co", "im")
AUTOR_MODELO_KEY = "autor_modelo"
AUTOR_MODELO_PLACEHOLDER_PREFIX = "por_fijar"
_AUTOR_MODELO_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?autor_modelo\s*:(.*)$", re.IGNORECASE
)
FICHA_CONTRACT_REL = ".agent/rules/common/backlog_ficha_contract.md"
CAUSA_CLAVE_AUSENTE = "clave_ausente_o_mal_escrita"
CAUSA_CLAVE_DUPLICADA = "clave_duplicada"
CAUSA_VALOR_FUERA_VOCAB = "valor_fuera_de_vocabulario"
CAUSA_FICHA_NO_PRESENTE = "ficha_no_presente_en_commit_de_alta"
CAUSA_AUTOR_MODELO_AUSENTE = "autor_modelo_ausente_o_duplicado"
CAUSA_AUTOR_MODELO_PLACEHOLDER = "autor_modelo_placeholder_o_mal_formado"
CARRIL_KEY = "carril"
CARRIL_VALUES = ("L", "E", "E-r", "D")
CARRIL_PILAR = "P42"
RESERVA_ACTIVA_KEY = "reserva_activa"
CAUSA_CARRIL_AUSENTE = "carril_ausente_o_mal_escrito"
CAUSA_CARRIL_DUPLICADO = "carril_duplicado"
CAUSA_CARRIL_FUERA_VOCAB = "carril_fuera_de_vocabulario"
CAUSA_TABLA_L1_L10_INCOMPLETA = "tabla_l1_l10_incompleta"
# Forma canonica de id del contrato (requisito F2.1): acepta legacy WP-/WT-.
ID_RE = re.compile(r"\b[A-Z]{2,6}-\d{4}-\d{2,3}[a-z]{0,2}\b")
# Patron de admision adicional: ID_RE conserva su frontera historica de hasta
# dos letras, pero las filas nuevas deben ser detectables tambien cuando el
# sufijo tiene tres o mas letras.
_MULTI_LETTER_ID_RE = re.compile(r"\b[A-Z]{2,6}-\d{4}-\d{2,3}[a-z]{2,}\b")
# Lista cerrada de IDs de dos letras que ya existieron con fila (vivos,
# archivados o dados de baja); solo eximen de la regla de una letra (una re-alta
# sigue exigiendo recibo); no se amplia.
ONE_LETTER_LEGACY_IDS = frozenset(
    {
        "WOT-2026-059aa",
        "WOT-2026-059ab",
        "WOT-2026-070aa",
        "WOT-2026-146aa",
        "WOT-2026-146ab",
        "WOT-2026-146ac",
        "WOT-2026-239aa",
        "WOT-2026-239ab",
        "WOT-2026-387ab",
    }
)

VER_SIN_RECIBO = "SIN_RECIBO"
VER_WARN_GRANDFATHERED = "WARN_GRANDFATHERED"
VER_INCOHERENTE = "RECIBO_INCOHERENTE"
VER_CONCURRENTE = "ALTA_CONCURRENTE"
CAUSA_SIN_MARCADOR = "SIN_MARCADOR"
CAUSA_JSON_NO_PARSEA = "JSON_NO_PARSEA"
CAUSA_CANDIDATO_AJENO = "CANDIDATO_AJENO"
VER_COHERENTE = "RECIBO_COHERENTE"
VER_OTRA_RAMA = "ID_EN_OTRA_RAMA"
VER_PRIMARY_SOURCE_CONFORME = "PRIMARY_SOURCE_CHECK_CONFORME"
VER_PRIMARY_SOURCE_NO_CONFORME = "PRIMARY_SOURCE_CHECK_NO_CONFORME"
VER_FAMILIA_DIVERGENTE = "NUMERACION_FAMILIA_DIVERGENTE"
VER_ID_DE_MAS_DE_UNA_LETRA = "ID_DE_MAS_DE_UNA_LETRA"
PRIMARY_SOURCE_RETROACTIVE_EXEMPT = frozenset(
    {
        "WOT-2026-231e",
        "WOT-2026-237b",
        "WOT-2026-146b",
        "WOT-2026-174b",
        "WOT-2026-215c",
        # DEC 2026-12-04, messageId 5be64f90-3d38-4669-9fe5-4f6f300c5a00 (usuario): altas de
        # 088p y 141b sin recibo de fuente primaria en el commit de alta. WOT-2026-231r.
        "WOT-2026-088p",
        "WOT-2026-141b",
        # DEC 2026-12-08, messageId e0f1a909-9669-4765-ab1e-1a6bbf39cde8 (usuario, 'a'):
        # altas cuyas citas de fuente primaria eran validas al admitirse pero el guard
        # las re-mide contra el HEAD del motor, que cambio con la poda de WOT-2026-284a
        # (AGENTS.md y .claude/rules). Lista cerrada: nunca por fecha ni corte.
        "WOT-2026-146s",
        "WOT-2026-226e",
        "WOT-2026-266d",
        "WOT-2026-281a",
        "WOT-2026-283a",
        # DEC 2026-12-11T23:20:17Z, messageId 9556aa2d-9b76-4f53-85fc-4110e633daf5
        # (usuario): exencion retroactiva NOMINAL de 5 altas. Lista cerrada: nunca
        # por fecha ni corte. Se retira cuando las 5 queden regularizadas con
        # fichas y recibos historicos conformes. WOT-2026-397a.
        "WOT-2026-369b",
        "WOT-2026-146x",
        "WOT-2026-387j",
        "WOT-2026-232j",
        "WOT-2026-390a",
        # DEC 2026-12-17T14:20:45Z, messageId e3d47c4b-df56-4bee-b85a-74f202241449
        # (usuario): exencion retroactiva nominal de 232q y 402a por hallazgo
        # PRIMARY_SOURCE_CHECK_NO_CONFORME en sus commits de alta.
        # Commits de alta: bc575aa54a9a (232q) y c0144d8dbdf0 (402a).
        # Lista cerrada: nunca por fecha ni corte. Se retira al regularizar las
        # 5 altas amparadas con fichas y recibos historicos conformes. WOT-2026-397b.
        "WOT-2026-232q",
        "WOT-2026-402a",
        # DEC 2026-12-20, messageId 2794a96d-769c-474e-ac6e-28c390639e0c
        # (usuario): 3 altas sin recibo de fuente primaria en su commit de alta.
        # Lista cerrada: nunca por fecha ni corte. WOT-2026-576.
        "WOT-2026-568",
        "WOT-2026-568b",
        "WOT-2026-569",
        # DEC 2026-12-24, messageId e032642c-37f6-4d7c-873b-247010c50aa6
        # (usuario): alta de 104w, commit 380d42e044f0. Su cita de fuente primaria
        # (prompts/builder_invocation_contract.md, linea 365) era valida al
        # admitirse; WOT-2026-127c (530e5a497) desplazo ese texto a la 569 y el
        # guard la re-mide contra el motor actual. Misma causa que DEC e0f1a909.
        # Lista cerrada: nunca por fecha ni corte. WOT-2026-397c.
        "WOT-2026-104w",
    }
)  # DEC 2026-11-27, messageId ee81f56e-9921-46df-af71-e2e01b6030fd (usuario, '1', opcion 1): exencion retroactiva nombrada, nunca por fecha/corte. WOT-2026-231f.
# Tabla cerrada de commits de alta que pueden recibir la degradacion
# retroactiva de PRIMARY_SOURCE_CHECK. Cada sha es el prefijo de 12 caracteres
# documentado en la ficha o comentario de la alta correspondiente.
PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS = {
    "WOT-2026-231e": frozenset({"2ef767a50dcb"}),
    "WOT-2026-237b": frozenset({"11416c96d4f7"}),
    "WOT-2026-146b": frozenset({"0ddd1296b81e"}),
    "WOT-2026-174b": frozenset({"79bdfe0cff35"}),
    "WOT-2026-215c": frozenset({"ff8b4205ba19"}),
    "WOT-2026-088p": frozenset({"351ddb6df4e3"}),
    "WOT-2026-141b": frozenset({"b54bf8cb23db"}),
    "WOT-2026-146s": frozenset({"1ddc49e4f852"}),
    "WOT-2026-226e": frozenset({"b2d2df77b93a"}),
    "WOT-2026-266d": frozenset({"5bb00e7a6ee1"}),
    "WOT-2026-281a": frozenset({"9bb547f615da"}),
    "WOT-2026-283a": frozenset({"f5a0b4a3b865"}),
    "WOT-2026-369b": frozenset({"585234b6ff33"}),
    "WOT-2026-146x": frozenset({"7880ea8fe4c2"}),
    "WOT-2026-387j": frozenset({"15dac8f4f284"}),
    "WOT-2026-232j": frozenset({"f17805345a79"}),
    "WOT-2026-390a": frozenset({"fb944d9090ba"}),
    "WOT-2026-232q": frozenset({"bc575aa54a9a"}),
    "WOT-2026-402a": frozenset({"c0144d8dbdf0"}),
    # DEC 2026-12-20, messageId 2794a96d-769c-474e-ac6e-28c390639e0c
    # (usuario): lista cerrada, nunca por fecha ni corte. WOT-2026-576.
    "WOT-2026-568": frozenset({"7f5cf7017fbb"}),
    "WOT-2026-568b": frozenset({"31da3555cf70"}),
    "WOT-2026-569": frozenset({"3e0049890ced"}),
    # DEC 2026-12-24, messageId e032642c-37f6-4d7c-873b-247010c50aa6
    # (usuario): lista cerrada, nunca por fecha ni corte. WOT-2026-397c.
    "WOT-2026-104w": frozenset({"380d42e044f0"}),
}
PRIMARY_SOURCE_EXEMPT_DEC_E0F1A909 = frozenset(
    {
        "WOT-2026-146s",
        "WOT-2026-226e",
        "WOT-2026-266d",
        "WOT-2026-281a",
        "WOT-2026-283a",
    }
)  # subconjunto de PRIMARY_SOURCE_RETROACTIVE_EXEMPT amparado por DEC e0f1a909.
PRIMARY_SOURCE_EXEMPT_DEC_9556AA2D = frozenset(
    {
        "WOT-2026-369b",
        "WOT-2026-146x",
        "WOT-2026-387j",
        "WOT-2026-232j",
        "WOT-2026-390a",
    }
)  # subconjunto de PRIMARY_SOURCE_RETROACTIVE_EXEMPT amparado por DEC 9556aa2d (WOT-2026-397a).
PRIMARY_SOURCE_EXEMPT_DEC_E3D47C4B = frozenset(
    {
        "WOT-2026-232q",
        "WOT-2026-402a",
    }
)  # subconjunto de PRIMARY_SOURCE_RETROACTIVE_EXEMPT amparado por DEC e3d47c4b (WOT-2026-397b).
PRIMARY_SOURCE_EXEMPT_DEC_2794A96D = frozenset(
    {
        "WOT-2026-568",
        "WOT-2026-568b",
        "WOT-2026-569",
    }
)  # subconjunto de PRIMARY_SOURCE_RETROACTIVE_EXEMPT amparado por DEC 2794a96d (WOT-2026-576). Lista cerrada: nunca por fecha ni corte.
# Subconjunto de PRIMARY_SOURCE_RETROACTIVE_EXEMPT amparado por
# DEC e032642c-37f6-4d7c-873b-247010c50aa6 (WOT-2026-397c).
# Lista cerrada: nunca por fecha ni corte.
PRIMARY_SOURCE_EXEMPT_DEC_104W = frozenset({"WOT-2026-104w"})
VER_PRIMARY_SOURCE_WARN_RETROACTIVE = "PRIMARY_SOURCE_CHECK_WARN_RETROACTIVE"
# DEC 2026-11-27, messageId 5ed73b6a-0792-4ec3-82db-614355d13ac5 (usuario): exencion
# retroactiva del gate 6p (admision) para los 11 hallazgos medidos. Arreglo de fondo:
# WOT-2026-161c. Lista cerrada: nunca por fecha ni corte. Cada tupla es
# (candidato_id, commit_sha12, veredicto_original); casa EXACTAMENTE o no degrada.
ADMISSION_6P_RETROACTIVE_EXEMPT = frozenset(
    {
        ("WOT-2026-232b", "e27d130640ee", "SIN_RECIBO"),
        ("WOT-2026-175d", "b0bd43aa083a", "SIN_RECIBO"),
        ("WOT-2026-175e", "b0bd43aa083a", "SIN_RECIBO"),
        ("WOT-2026-205a", "b0bd43aa083a", "SIN_RECIBO"),
        ("WOT-2026-231d", "b0bd43aa083a", "SIN_RECIBO"),
        ("WOT-2026-233b", "0488f86049ee", "ALTA_CONCURRENTE"),
        ("WOT-2026-237a", "11416c96d4f7", "ALTA_CONCURRENTE"),
        ("WOT-2026-237b", "11416c96d4f7", "ALTA_CONCURRENTE"),
        ("WOT-2026-232b", "e27d130640ee", "LENTES_TR_NO_CONFORME"),
        ("WOT-2026-231f", "397be8a9e923", "LENTES_TR_NO_CONFORME"),
        ("WOT-2026-175d", "b0bd43aa083a", "LENTES_TR_NO_CONFORME"),
        # DEC 2026-12-10T23:28:22Z, messageId e867021f-15f1-4dbd-a473-9b8670dbbd78 (usuario): "1. hacemos excencion". WOT-2026-392a.
        ("WOT-2026-127i", "ff49ab446381", "ID_EN_OTRA_RAMA"),
        # Ampliacion DEC 2026-11-27, messageId bc710729-b42c-470a-94ab-7baf8ef2f2db
        # (usuario): los 2 hallazgos del commit de alta de 231e. El RECIBO_INCOHERENTE
        # no lleva candidato_id porque su recibo no parsea como JSON: su clave real
        # es (None, sha12, veredicto) y solo casa en ese commit.
        ("WOT-2026-231e", "2ef767a50dcb", "SIN_RECIBO"),
        (None, "2ef767a50dcb", "RECIBO_INCOHERENTE"),
        # DEC 2026-12-04, messageId 5be64f90-3d38-4669-9fe5-4f6f300c5a00 (usuario): c-14 del commit
        # de alta de 141b. WOT-2026-231r.
        ("WOT-2026-141b", "b54bf8cb23db", "LENTES_TR_NO_CONFORME"),
        # DEC bd521da6 (WOT-2026-262a), messageId bd521da6-316d-4c3b-b576-98aa2256970c
        # (usuario): c-14 de cuatro altas del destino. Lista cerrada: nunca por fecha ni corte.
        ("WOT-2026-017d", "91f75505ad31", "LENTES_TR_NO_CONFORME"),
        ("WOT-2026-109f", "060b4ded923c", "LENTES_TR_NO_CONFORME"),
        ("WOT-2026-088x", "9c0162d835c2", "LENTES_TR_NO_CONFORME"),
        ("WOT-2026-088y", "1b2f6c39d2f6", "LENTES_TR_NO_CONFORME"),
        # DEC 2026-12-11T23:20:17Z, messageId 9556aa2d-9b76-4f53-85fc-4110e633daf5
        # (usuario): c-14 de 369b, exencion retroactiva nominal. WOT-2026-397a.
        ("WOT-2026-369b", "585234b6ff33", "LENTES_TR_NO_CONFORME"),
        # DEC 2026-12-17T14:20:45Z, messageId e3d47c4b-df56-4bee-b85a-74f202241449
        # (usuario): c-14 de 146j y 276d. Lista cerrada: nunca por fecha ni
        # corte. Se retira al regularizar las 5 altas amparadas con fichas y
        # recibos historicos conformes. WOT-2026-397b.
        ("WOT-2026-146j", "6c99d97b3875", "SIN_RECIBO"),
        ("WOT-2026-146j", "6c99d97b3875", "LENTES_TR_NO_CONFORME"),
        ("WOT-2026-276d", "9d54e3654ee3", "LENTES_TR_NO_CONFORME"),
        # DEC 2026-12-20, messageId 2794a96d-769c-474e-ac6e-28c390639e0c
        # (usuario): exencion retroactiva nominal de 15 altas de admision.
        # Lista cerrada: nunca por fecha ni corte; cada tupla casa exactamente
        # o no degrada. WOT-2026-576.
        ("WOT-2026-546", "7b3ed8ee4e98", "RECIBO_INCOHERENTE"),
        ("WOT-2026-548", "6de142121acf", "ALTA_CONCURRENTE"),
        ("WOT-2026-550", "9da9fd1dfd86", "ALTA_CONCURRENTE"),
        ("WOT-2026-552", "380b1207ad8c", "ALTA_CONCURRENTE"),
        ("WOT-2026-553", "ec30ac436995", "ALTA_CONCURRENTE"),
        ("WOT-2026-554", "76e32954e043", "ALTA_CONCURRENTE"),
        ("WOT-2026-547", "84d03313ae47", "ALTA_CONCURRENTE"),
        ("WOT-2026-549", "aa53a0e2da86", "ALTA_CONCURRENTE"),
        ("WOT-2026-480b", "785dd15524e9", "ALTA_CONCURRENTE"),
        ("WOT-2026-556", "46c7c1c0fd21", "ALTA_CONCURRENTE"),
        ("WOT-2026-566", "256a0f7d2516", "ALTA_CONCURRENTE"),
        ("WOT-2026-229j", "72b75b2c100c", "ALTA_CONCURRENTE"),
        ("WOT-2026-087", "ddb597f420e5", "ALTA_CONCURRENTE"),
        ("WOT-2026-229k", "4e54e250d297", "ALTA_CONCURRENTE"),
        ("WOT-2026-229l", "bbaf1b978ffb", "ALTA_CONCURRENTE"),
    }
)
VER_ADMISSION_WARN_RETROACTIVE = "ADMISSION_6P_WARN_RETROACTIVE"
FAIL_VERDICTS = (
    VER_SIN_RECIBO,
    VER_INCOHERENTE,
    VER_CONCURRENTE,
    VER_OTRA_RAMA,
    LENTES_TR_NO_CONFORME,
    VER_PRIMARY_SOURCE_NO_CONFORME,
    VER_FAMILIA_DIVERGENTE,
    VER_ID_DE_MAS_DE_UNA_LETRA,
)
SEMI_FAIL_VERDICTS = (VER_WARN_GRANDFATHERED,)
SEMANTIC_TIPOS = {"DUPLICADO_DE", "ABSORBE_A", "VINCULADA_A"}
VALID_PROPUESTA_TIPOS = SEMANTIC_TIPOS | {"NUEVA"}
RECIBO_VERSION = 1


def id_de_mas_de_una_letra(ticket_id: str) -> bool:
    """Indica si un ID lleva mas de una letra y no es historico amnistiado.

    Before: ``ticket_id`` es el identificador de una fila, ficha o recibo que
        puede conservar la forma historica de ``ID_RE``.
    During: aplica el patron especifico de dos o mas letras y consulta la lista
        cerrada de IDs historicos, sin modificar ``ID_RE``.
    After: devuelve ``True`` solo para un ID de alta no historica que viola el
        canon de una sola letra.
    """
    return bool(
        isinstance(ticket_id, str)
        and _MULTI_LETTER_ID_RE.fullmatch(ticket_id)
        and ticket_id not in ONE_LETTER_LEGACY_IDS
    )


def _ticket_id_is_recognized(ticket_id: str) -> bool:
    """Comprueba la forma de ID que el guard puede auditar en una fila.

    Before: ``ticket_id`` procede de una celda de ticket o de un nombre de
        ficha.
    During: conserva ``ID_RE`` para IDs historicos de hasta dos letras y anade
        el patron de dos o mas letras para no perder un sufijo de tres letras.
    After: devuelve ``True`` cuando el ID puede entrar en el flujo de admision.
    """
    return bool(
        isinstance(ticket_id, str)
        and (ID_RE.fullmatch(ticket_id) or _MULTI_LETTER_ID_RE.fullmatch(ticket_id))
    )


def _ticket_numbering_message(ticket_id: str) -> str:
    """Construye la causa accionable para un ID con dos o mas letras.

    Before: ``ticket_id`` satisface ``id_de_mas_de_una_letra``.
    During: extrae el NNN cuando la forma permite identificar una familia.
    After: devuelve una causa estable que indica la siguiente letra libre o
        el uso de un numero nuevo al agotar la familia.
    """
    family_match = re.search(r"-(\d{2,3})[a-z]{2,}$", ticket_id)
    family = family_match.group(1) if family_match is not None else "NNN"
    return (
        f"{VER_ID_DE_MAS_DE_UNA_LETRA}: {ticket_id} lleva mas de una letra; "
        f"ticket relacionado = siguiente letra libre de la familia {family}; "
        "si la familia esta agotada (z) o no hay familia, numero nuevo"
    )


EXT_RECOUNT_MARKDOWN = "markdown"
EXT_RECOUNT_LINES = "lines"
EXT_RECOUNT_INBOX = "inbox"
_TIPO_RECOUNT = {
    "backlog": EXT_RECOUNT_MARKDOWN,
    "archive": EXT_RECOUNT_MARKDOWN,
    "memoria": EXT_RECOUNT_LINES,
    "inbox": EXT_RECOUNT_INBOX,
}


class MeasurementError(RuntimeError):
    """Fallo de medicion (git/IO): rc=2, nunca un veredicto."""


class GitTimeoutError(MeasurementError):
    """Operacion Git excedio su limite y no permite emitir un veredicto."""


def parse_ficha_lenses(text: str) -> dict:
    """Extrae el triador y los veredictos de lentes de una ficha.

    Before: `text` contiene `triador_modelo: backend|model` y cero o mas
        lineas `lente_N: backend|model|veredicto`.
    During: valida exactamente dos partes para el triador y tres para cada
        lente, sin convertir valores no textuales ni aceptar partes vacias.
    After: devuelve `triador` y la lista ordenada de lentes, o lanza
        `MeasurementError` para una declaracion no medible.
    """
    triador: tuple[str, str] | None = None
    lenses: list[tuple[int, str, str, str]] = []
    seen_keys: set[str] = set()
    seen_numbers: dict[int, tuple[str, str]] = {}
    for line in text.splitlines():
        key, separator, raw_value = line.partition(":")
        normalized_key = key.strip().casefold()
        if normalized_key == "triador_modelo":
            parts = [part.strip() for part in raw_value.split("|")]
            if not separator or len(parts) != 2 or any(not part for part in parts):
                raise MeasurementError("triador_modelo mal formado")
            triador = (parts[0], parts[1])
            continue
        match = re.fullmatch(r"lente_(\d+)", normalized_key)
        if match is None:
            continue
        parts = [part.strip() for part in raw_value.split("|")]
        if not separator or len(parts) != 3 or any(not part for part in parts):
            raise MeasurementError(f"{normalized_key} mal formada")
        number = int(match.group(1))
        identity = (parts[0].casefold(), parts[1].casefold())
        if number < 1 or normalized_key in seen_keys:
            raise MeasurementError(f"{normalized_key} mal formada")
        previous = seen_numbers.get(number)
        if previous is not None and previous != identity:
            raise MeasurementError(f"{normalized_key} mal formada")
        seen_keys.add(normalized_key)
        seen_numbers[number] = identity
        lenses.append((number, parts[0], parts[1], parts[2]))
    if triador is None:
        raise MeasurementError("falta triador_modelo")
    lenses.sort(key=lambda item: item[0])
    return {
        "triador": triador,
        "lentes": [(backend, model, verdict) for _, backend, model, verdict in lenses],
    }


def _tr_read_backend_keys() -> dict:
    """Lee una vez el registro de backends y normaliza sus fallos.

    Before: el motor puede tener un registro ausente, roto o con forma invalida.
    During: carga ``ensemble_registry.backend_keys`` y valida que sea no vacio.
    After: devuelve el registro o lanza ``MeasurementError`` sin propagar la
        excepcion de configuracion original.
    """
    from scripts.ensemble_dispatch import load_motor_config

    try:
        config = load_motor_config()
        registry = config["ensemble_registry"]
        backend_keys = registry["backend_keys"]
        if (
            not isinstance(registry, dict)
            or not isinstance(backend_keys, dict)
            or not backend_keys
        ):
            raise TypeError("ensemble_registry.backend_keys no es un registro no vacio")
    except Exception as exc:
        # AgentsConfigError hereda de Exception y la CLI no la recoge.
        raise MeasurementError(f"registro de backends ilegible: {exc}") from exc
    return backend_keys


def _tr_model_failures(
    triador: tuple[str, str],
    triador_family: str,
    resolved: list[tuple[str, str, str, str]],
    unique_resolved: list[tuple[str, str, str, str]],
) -> tuple[list[str], list[str]]:
    """Compara el triador y las parejas de lentes por modelo.

    Before: todas las parejas ya tienen familia resuelta.
    During: aplica ``relacion_modelos`` al triador, a cada lente y a cada pareja.
    After: devuelve fallos rc 1 y lineas no verificables rc 2 separadas.
    """
    from scripts.flight.resolver_asignacion import LINEAS_POR_FAMILIA, relacion_modelos

    failures: list[str] = []
    unverifiable: list[str] = []
    triador_model = (triador_family, triador[1])
    for backend, model, _verdict, family in resolved:
        relation = relacion_modelos(triador_model, (family, model))
        if relation == "mismo":
            if triador_family in LINEAS_POR_FAMILIA:
                failures.append(
                    f"lente {backend}/{model} es el mismo modelo que el triador "
                    f"{triador[0]}/{triador[1]}; las versiones de una misma linea "
                    "cuentan como el mismo modelo; usa otro modelo"
                )
            else:
                failures.append(
                    f"lente {backend}/{model} comparte familia con el triador "
                    f"{triador[0]}/{triador[1]}; usa una lente de otra familia"
                )
        elif relation == "no_verificable":
            unverifiable.append(
                f"NO VERIFICABLE: no se puede identificar el modelo de la lente "
                f"{backend}/{model} frente al triador {triador[0]}/{triador[1]}; "
                "usa un modelo registrado"
            )
    for index, left in enumerate(unique_resolved):
        for right in unique_resolved[index + 1 :]:
            relation = relacion_modelos((left[3], left[1]), (right[3], right[1]))
            if relation == "mismo":
                if left[3] in LINEAS_POR_FAMILIA:
                    failures.append(
                        f"lentes {left[0]}/{left[1]} y {right[0]}/{right[1]} son el "
                        "mismo modelo; las versiones de una misma linea cuentan "
                        "como el mismo modelo; usa dos modelos distintos"
                    )
                else:
                    failures.append(
                        f"lentes {left[0]}/{left[1]} y {right[0]}/{right[1]} "
                        f"comparten familia {left[3]}; usa dos lentes de familias distintas"
                    )
            elif relation == "no_verificable":
                unverifiable.append(
                    f"NO VERIFICABLE: no se puede identificar el modelo entre las "
                    f"lentes {left[0]}/{left[1]} y {right[0]}/{right[1]}; "
                    "usa modelos registrados"
                )
    return failures, unverifiable


def _tr_laboratory_failure(
    triador: tuple[str, str],
    triador_family: str,
    unique_resolved: list[tuple[str, str, str, str]],
    backend_keys: dict,
) -> tuple[list[str], list[str]]:
    """Comprueba la lente de laboratorio distinto al del triador.

    Before: ``backend_keys`` es un registro validado y las familias estan
        resueltas.
    During: compara laboratorios conocidos de las lentes unicas con el triador.
    After: devuelve un fallo rc 1 o una no verificabilidad rc 2.
    """
    from scripts.flight.resolver_asignacion import laboratorio

    triador_lab = laboratorio(triador_family, backend_keys)
    if triador_lab is None:
        return [], [
            f"NO VERIFICABLE: laboratorio desconocido del triador "
            f"{triador[0]}/{triador[1]}"
        ]
    if any(
        (lens_lab := laboratorio(family, backend_keys)) is not None
        and lens_lab.casefold() != triador_lab.casefold()
        for _backend, _model, _verdict, family in unique_resolved
    ):
        return [], []
    names = ", ".join(
        f"{backend}/{model}" for backend, model, _v, _f in unique_resolved
    )
    return [
        f"ninguna de las lentes ({names}) tiene un laboratorio distinto al del "
        f"triador {triador[0]}/{triador[1]}; usa una lente de otro laboratorio"
    ], []


def check_tr_lenses(ficha_text: str) -> tuple[int, list[str]]:
    """Comprueba c-14 por modelo, laboratorio y veredicto.

    Before: `ficha_text` contiene las declaraciones planas de la ficha del TR.
    During: resuelve familias, compara modelos y consulta el registro de
        laboratorios mediante los resolvedores canonicos.
    After: devuelve rc 0 conforme, rc 1 por incumplimiento, o rc 2 si la
        medicion no es posible; no escribe nada.
    """
    parsed = parse_ficha_lenses(ficha_text)
    lenses = parsed["lentes"]
    if not lenses:
        return 2, [LENTES_TR_SIN_VEREDICTOS_MSG]
    from scripts.check_loop_execution import FamilyResolutionError, model_family

    try:
        triador_family = model_family(*parsed["triador"])
        resolved = [(*lens, model_family(lens[0], lens[1])) for lens in lenses]
    except FamilyResolutionError as exc:
        return 2, [f"MEDICION_FALLIDA: {exc}"]
    unique_lenses = {
        (backend.casefold(), model.casefold()) for backend, model, _verdict in lenses
    }
    if len(unique_lenses) < 2:
        return 1, [
            "VEREDICTO: LENTES_TR_NO_CONFORME",
            "una sola lente declarada dos veces; se requieren dos lentes distintas",
        ]
    unique_resolved: list[tuple[str, str, str, str]] = []
    seen_resolved: set[tuple[str, str]] = set()
    for lens in resolved:
        identity = (lens[0].casefold(), lens[1].casefold())
        if identity not in seen_resolved:
            seen_resolved.add(identity)
            unique_resolved.append(lens)
    failures = [
        f"lente {backend}/{model} declara veredicto {verdict!r}; solo APPROVE cuenta"
        for backend, model, verdict, _family in resolved
        if verdict not in LENSES_VERDICTS
    ]
    model_failures, unverifiable = _tr_model_failures(
        parsed["triador"], triador_family, resolved, unique_resolved
    )
    failures.extend(model_failures)
    try:
        backend_keys = _tr_read_backend_keys()
    except MeasurementError as exc:
        unverifiable.append(f"MEDICION_FALLIDA: {exc}")
    else:
        lab_failures, lab_unverifiable = _tr_laboratory_failure(
            parsed["triador"], triador_family, unique_resolved, backend_keys
        )
        failures.extend(lab_failures)
        unverifiable.extend(lab_unverifiable)
    if failures:
        return 1, ["VEREDICTO: LENTES_TR_NO_CONFORME", *failures, *unverifiable]
    if unverifiable:
        return 2, unverifiable
    return 0, [
        "VEREDICTO: LENTES_TR_CONFORME",
        f"veredictos registrados: {len(lenses)}; familia del triador: {triador_family}",
    ]


def _tr_admission_lenses(ficha_text: str) -> list[tuple[str, str, str]]:
    """Extrae claves y parejas de lente con la misma regla que c-14.

    Before: ``ficha_text`` contiene las declaraciones planas de una ficha TR.
    During: recorre las líneas, normaliza la clave y conserva solo las claves
        que hacen ``fullmatch`` de la forma ``lente_N``.
    After: devuelve ``(clave, backend, modelo)`` en el orden de la ficha.
    """
    lenses: list[tuple[str, str, str]] = []
    for line in ficha_text.splitlines():
        key, separator, raw_value = line.partition(":")
        normalized_key = key.strip().casefold()
        if separator and re.fullmatch(r"lente_\d+", normalized_key):
            parts = [part.strip() for part in raw_value.split("|")]
            lenses.append((normalized_key, parts[0], parts[1]))
    return lenses


def _first_admission_evidence_file(values: list[str]) -> list[str]:
    """Normaliza el primer informe Markdown citado por cada línea.

    Before: ``values`` contiene los valores de una clave de evidencia de la
        cabecera, posiblemente repetida.
    During: busca nombres ``.md``, ignora nombres cuyo último componente
        comienza por ``ficha_`` y normaliza separadores y mayúsculas.
    After: devuelve un nombre por línea que cita un informe admisible.
    """
    pattern = re.compile(r"[^\s`|;,()\[\]\"'=]+\.md\b", re.IGNORECASE)
    files: list[str] = []
    for value in values:
        for match in pattern.finditer(value):
            normalized = match.group(0).replace("\\", "/").casefold()
            if not normalized.rsplit("/", 1)[-1].startswith("ficha_"):
                files.append(normalized)
                break
    return files


def _same_admission_evidence_file(left: str, right: str) -> bool:
    """Compara dos rutas de evidencia con coincidencia por sufijo de ruta.

    Before: ``left`` y ``right`` son nombres Markdown normalizados.
    During: compara igualdad exacta o si una ruta termina en la otra tras una
        barra, sin confundir nombres parecidos ni carpetas distintas.
    After: devuelve ``True`` solo cuando ambos nombres representan el mismo
        fichero según el contrato de admisión.
    """
    return left == right or left.endswith(f"/{right}") or right.endswith(f"/{left}")


def _tr_admission_evidence(
    header: dict[str, list[str]], lens_keys: list[str]
) -> tuple[list[str], list[tuple[str, list[str]]], list[str]]:
    """Recoge evidencias de revisor y lentes y sus avisos de ausencia.

    Before: ``header`` es la cabecera ya aislada y ``lens_keys`` son las claves
        de lente declaradas por c-14.
    During: une las claves derivadas de las lentes con todas las claves
        ``evidencia_lente_N`` y toma el primer informe de cada línea.
    After: devuelve evidencias del revisor, grupos de evidencias por lente y
        avisos para claves ausentes o sin un informe Markdown.
    """
    lens_evidence_keys: list[str] = []
    for lens_key in lens_keys:
        key = f"evidencia_{lens_key}"
        if key not in lens_evidence_keys:
            lens_evidence_keys.append(key)
    for key in header:
        if re.fullmatch(r"evidencia_lente_\d+", key) and key not in lens_evidence_keys:
            lens_evidence_keys.append(key)
    evidence_keys = ["evidencia_revisor", *lens_evidence_keys]
    files_by_key: dict[str, list[str]] = {}
    warnings: list[str] = []
    for key in evidence_keys:
        files = _first_admission_evidence_file(header.get(key, []))
        files_by_key[key] = files
        if not files:
            warnings.append(f"AVISO: {key} falta o no cita ningun .md; no se compara")
    lens_groups = [(key, files_by_key[key]) for key in lens_evidence_keys]
    return files_by_key["evidencia_revisor"], lens_groups, warnings


def _tr_admission_reviewer(
    header: dict[str, list[str]],
) -> tuple[tuple[str, str] | None, str | None, list[str], list[str]]:
    """Valida la declaración de revisor en la cabecera.

    Before: ``header`` contiene los valores normalizados anteriores al cuerpo.
    During: valida unicidad, forma y el veredicto permitido de ``revisor``.
    After: devuelve pareja, veredicto, fallos y avisos sin resolver familias.
    """
    values = header.get("revisor", [])
    failures: list[str] = []
    warnings: list[str] = []
    if not values:
        return (
            None,
            None,
            failures,
            ["AVISO: falta revisor:; no se comprueba su familia"],
        )
    malformed = len(values) != 1
    parts = [part.strip() for part in values[0].split("|")] if not malformed else []
    malformed = malformed or len(parts) != 3 or any(not part for part in parts)
    if malformed:
        failures.append(
            "revisor: repetido o mal formado; deja una sola linea "
            "'revisor: backend|modelo|APPROVE'"
        )
        return None, None, failures, warnings
    pair = (parts[0], parts[1])
    verdict = parts[2]
    if verdict not in LENSES_VERDICTS:
        failures.append(
            f"revisor: declara veredicto {verdict!r}; solo APPROVE "
            "cuenta; repite la revision hasta APPROVE"
        )
    return pair, verdict, failures, warnings


def _tr_admission_lab_failures(
    triador_family: str,
    reviewer_family: str,
    triador_pair: tuple[str, str],
    reviewer_pair: tuple[str, str],
    lenses: list[tuple[str, str, str]],
    families: list[str],
) -> tuple[int, list[str], list[str]]:
    """Comprueba la independencia de laboratorio de una admision.

    Before: las familias del triador, revisor y lentes estan resueltas.
    During: lee el registro una vez y compara los laboratorios conocidos.
    After: devuelve fallos y no verificables, o la medicion fallida del registro.
    """
    from scripts.flight.resolver_asignacion import laboratorio

    try:
        backend_keys = _tr_read_backend_keys()
    except MeasurementError as exc:
        return 2, [f"MEDICION_FALLIDA: {exc}"], []
    triador_lab = laboratorio(triador_family, backend_keys)
    reviewer_lab = laboratorio(reviewer_family, backend_keys)
    unverifiable: list[str] = []
    if reviewer_lab is None:
        unverifiable.append(
            f"NO VERIFICABLE: laboratorio desconocido del revisor "
            f"{reviewer_pair[0]}/{reviewer_pair[1]}"
        )
    if triador_lab is None or reviewer_lab is None:
        return 0, [], unverifiable
    if any(
        (lens_lab := laboratorio(family, backend_keys)) is not None
        and lens_lab.casefold() not in {triador_lab.casefold(), reviewer_lab.casefold()}
        for family in families
    ):
        return 0, [], unverifiable
    lens_names = ", ".join(f"{lens[0]} ({lens[1]}/{lens[2]})" for lens in lenses)
    return (
        0,
        [
            f"ninguna lente ({lens_names}) es a la vez de un laboratorio distinto al del triador "
            f"{triador_pair[0]}/{triador_pair[1]} y al del revisor "
            f"{reviewer_pair[0]}/{reviewer_pair[1]}; usa una lente de otro laboratorio"
        ],
        unverifiable,
    )


def _tr_admission_family_failures(
    triador_pair: tuple[str, str],
    reviewer_pair: tuple[str, str] | None,
    reviewer_verdict: str | None,
    lenses: list[tuple[str, str, str]],
) -> tuple[int, list[str], list[str]]:
    """Compara el modelo y el laboratorio del revisor con los de cada lente.

    Before: el revisor ya pasó la validación sintáctica y c-14 puede aportar
        líneas no verificables.
    During: resuelve modelos y consulta el registro compartido de backends.
    After: devuelve rc 0 con fallos separados o rc 2 por medición fallida.
    """
    if reviewer_pair is None or reviewer_verdict not in LENSES_VERDICTS:
        return 0, [], []
    from scripts.check_loop_execution import FamilyResolutionError, model_family
    from scripts.flight.resolver_asignacion import LINEAS_POR_FAMILIA, relacion_modelos

    try:
        triador_family = model_family(*triador_pair)
        reviewer_family = model_family(*reviewer_pair)
        families = [model_family(lens[1], lens[2]) for lens in lenses]
    except FamilyResolutionError as exc:
        return 2, [f"MEDICION_FALLIDA: {exc}"], []
    failures: list[str] = []
    unverifiable: list[str] = []
    for lens, lens_family in zip(lenses, families, strict=True):
        relation = relacion_modelos(
            (reviewer_family, reviewer_pair[1]), (lens_family, lens[2])
        )
        if relation == "mismo":
            if reviewer_family in LINEAS_POR_FAMILIA:
                failures.append(
                    f"revisor: y {lens[0]} ({lens[1]}/{lens[2]}) son el mismo "
                    f"modelo que el revisor {reviewer_pair[0]}/{reviewer_pair[1]}; "
                    "las versiones de una misma linea cuentan como el mismo modelo; "
                    "pasa otra lente de otro modelo y cita su informe"
                )
            else:
                failures.append(
                    f"revisor: y {lens[0]} son de la familia {reviewer_family} "
                    f"(lente {lens[1]}/{lens[2]}, revisor "
                    f"{reviewer_pair[0]}/{reviewer_pair[1]}); pasa otra lente de "
                    "otra familia y cita su informe"
                )
        elif relation == "no_verificable":
            unverifiable.append(
                f"NO VERIFICABLE: no se puede identificar el modelo de revisor: "
                f"y {lens[0]} ({lens[1]}/{lens[2]}) frente a "
                f"{reviewer_pair[0]}/{reviewer_pair[1]}; "
                "usa un modelo registrado"
            )
    lab_code, lab_failures, lab_unverifiable = _tr_admission_lab_failures(
        triador_family,
        reviewer_family,
        triador_pair,
        reviewer_pair,
        lenses,
        families,
    )
    if lab_code:
        return lab_code, lab_failures, lab_unverifiable
    failures.extend(lab_failures)
    unverifiable.extend(lab_unverifiable)
    return 0, failures, unverifiable


def _tr_admission_evidence_collisions(
    reviewer_files: list[str], lens_groups: list[tuple[str, list[str]]]
) -> tuple[list[str], list[str]]:
    """Detecta colisiones de evidencias del revisor y entre lentes.

    Before: los nombres ya están normalizados y agrupados por clave de lente.
    During: compara igualdad y coincidencia por sufijo de ruta.
    After: devuelve fallos de admisión y avisos por informe común entre lentes.
    """
    failures: list[str] = []
    warnings: list[str] = []
    for lens_key, lens_files in lens_groups:
        matching_file = next(
            (
                lens_file
                for reviewer_file in reviewer_files
                for lens_file in lens_files
                if _same_admission_evidence_file(reviewer_file, lens_file)
            ),
            None,
        )
        if matching_file is not None:
            failures.append(
                f"{lens_key} y evidencia_revisor citan el mismo fichero "
                f"{matching_file}; pasa otra lente de otro modelo y cita su informe"
            )
    for index, (left_key, left_files) in enumerate(lens_groups):
        for right_key, right_files in lens_groups[index + 1 :]:
            matching_file = next(
                (
                    left_file
                    for left_file in left_files
                    for right_file in right_files
                    if _same_admission_evidence_file(left_file, right_file)
                ),
                None,
            )
            if matching_file is not None:
                warnings.append(
                    f"AVISO: {left_key} y {right_key} citan el mismo fichero "
                    f"{matching_file}"
                )
    return failures, warnings


def check_tr_admission(ficha_text: str) -> tuple[int, list[str]]:
    """Comprueba las restricciones de admisión TR adicionales a c-14.

    Before: ``ficha_text`` contiene una ficha TR con ``triador_modelo`` y sus
        declaraciones de lente.
    During: conserva fallos medibles de c-14, acumula no verificables y exige
        modelos y laboratorios independientes para el revisor y las lentes.
    After: devuelve c-14 intacto por veredicto o medición; en otro caso devuelve
        rc 0, 1 o 2 con fallos, no verificables y avisos.
    """
    lens_code, lens_lines = check_tr_lenses(ficha_text)
    if lens_code == 1:
        return lens_code, lens_lines
    has_measurement_failure = any(
        line.startswith("MEDICION_FALLIDA: ") for line in lens_lines
    )
    lens_unverifiable = (
        lens_lines if lens_code == 2 and not has_measurement_failure else []
    )
    if lens_code == 2 and not lens_unverifiable:
        return lens_code, lens_lines

    header = _header_values(ficha_text)
    lenses = _tr_admission_lenses(ficha_text)
    lens_keys = [lens[0] for lens in lenses]
    reviewer_pair, reviewer_verdict, failures, warnings = _tr_admission_reviewer(header)
    family_code, family_failures, family_unverifiable = _tr_admission_family_failures(
        parse_ficha_lenses(ficha_text)["triador"],
        reviewer_pair,
        reviewer_verdict,
        lenses,
    )
    if family_code:
        return family_code, family_failures
    failures.extend(family_failures)
    unverifiable = [*lens_unverifiable, *family_unverifiable]
    reviewer_files, lens_groups, missing_warnings = _tr_admission_evidence(
        header, lens_keys
    )
    evidence_failures, collision_warnings = _tr_admission_evidence_collisions(
        reviewer_files, lens_groups
    )
    failures.extend(evidence_failures)
    warnings.extend(missing_warnings)
    warnings.extend(collision_warnings)

    if failures:
        return 1, [f"VEREDICTO: {LENTES_TR_NO_CONFORME}", *failures, *unverifiable]
    if unverifiable:
        return 2, unverifiable
    return 0, [*lens_lines, *warnings]


def check_ficha_contract(
    ficha_text: str,
) -> tuple[int, list[str], str | None, str | None]:
    """Comprueba la declaracion unica de ``redactada_por``.

    Before: ``ficha_text`` contiene el texto UTF-8 de una ficha, sin escribir
        nada en disco.
    During: identifica claves separadas por ``:`` sin distinguir mayusculas,
        cuenta duplicados y valida el valor contra el vocabulario publico.
    After: devuelve ``(rc, lineas, valor, causa)``; rc 0 solo representa una
        clave unica con valor permitido, y rc 1 describe la causa accionable.
    """
    markers: list[tuple[str, str, bool]] = []
    similar_keys: list[str] = []
    for raw in ficha_text.splitlines():
        key, separator, raw_value = raw.partition(":")
        stripped_key = key.strip()
        normalized_key = stripped_key.casefold()
        if normalized_key == REDACTADA_POR_KEY:
            markers.append(
                (
                    raw_value.strip().casefold() if separator else "",
                    stripped_key,
                    bool(separator),
                )
            )
        elif stripped_key:
            similar_keys.append(stripped_key)

    if not markers or (len(markers) == 1 and not markers[0][2]):
        close = difflib.get_close_matches(
            REDACTADA_POR_KEY, similar_keys, n=1, cutoff=0.8
        )
        if markers:
            detail = "mal escrita: la linea no lleva ':' tras la clave"
        elif close:
            detail = f"mal escrita: se encontro <{close[0]}>"
        else:
            detail = "ausente"
        return (
            1,
            [
                "VEREDICTO: FICHA_CONTRATO_NO_CONFORME",
                f"CAUSA {CAUSA_CLAVE_AUSENTE}: la clave esta {detail}; "
                f"anade una linea unica '{REDACTADA_POR_KEY}: tr|co|im' segun "
                f"{FICHA_CONTRACT_REL}",
            ],
            None,
            CAUSA_CLAVE_AUSENTE,
        )
    if len(markers) >= 2:
        return (
            1,
            [
                "VEREDICTO: FICHA_CONTRATO_NO_CONFORME",
                f"CAUSA {CAUSA_CLAVE_DUPLICADA}: conserva una sola linea "
                f"'{REDACTADA_POR_KEY}: ...' segun {FICHA_CONTRACT_REL}",
            ],
            None,
            CAUSA_CLAVE_DUPLICADA,
        )

    value = markers[0][0]
    if value not in REDACTADA_POR_VALUES:
        allowed = ", ".join(REDACTADA_POR_VALUES)
        return (
            1,
            [
                "VEREDICTO: FICHA_CONTRATO_NO_CONFORME",
                f"CAUSA {CAUSA_VALOR_FUERA_VOCAB}: valor encontrado "
                f"'{value}' no pertenece a ({allowed}); corrige la linea "
                f"segun {FICHA_CONTRACT_REL}",
            ],
            value or None,
            CAUSA_VALOR_FUERA_VOCAB,
        )
    return (
        0,
        ["VEREDICTO: FICHA_CONTRATO_CONFORME", f"{REDACTADA_POR_KEY}={value}"],
        value,
        None,
    )


def check_ficha_carril(  # noqa: C901
    ficha_text: str,
) -> tuple[int, list[str], str | None, str | None]:
    """Comprueba la declaracion de ``carril`` y la tabla L1-L10.

    Before: ``ficha_text`` contiene una ficha UTF-8 completa, sin escribir
        nada en disco.
    During: localiza una unica clave ``carril`` exacta en la cabecera, valida
        su vocabulario y exige exactamente una fila con estado para cada
        clausula L1..L10.
    After: devuelve ``(rc, lineas, valor, causa)``; rc 0 solo representa un
        carril valido y una tabla completa, mientras que rc 1 nombra una de
        las cuatro causas accionables del contrato publico.
    """
    header_lines: list[tuple[int, str]] = []
    for line_number, line in enumerate(ficha_text.splitlines(), start=1):
        if line.startswith("## "):
            break
        header_lines.append((line_number, line))

    exact_markers = [
        (line_number, line, line.partition(":")[2].strip())
        for line_number, line in header_lines
        if line.startswith(f"{CARRIL_KEY}:")
    ]
    malformed_pattern = re.compile(r"^\s*(?:[-*+]\s*)?carril\s*:", re.IGNORECASE)
    malformed_markers = [
        (line_number, line)
        for line_number, line in header_lines
        if malformed_pattern.match(line) is not None
        and not line.startswith(f"{CARRIL_KEY}:")
    ]
    value: str | None = None
    if len(exact_markers) >= 2:
        found = "; ".join(
            f"linea {line_number}: {line!r}"
            for line_number, line, _value in exact_markers
        )
        return _carril_failure(
            CAUSA_CARRIL_DUPLICADO,
            "hay varias lineas exactas ("
            f"{found}); conserva una sola linea 'carril: L|E|E-r|D'",
            None,
        )
    if len(exact_markers) == 1 and not malformed_markers:
        line_number, _line, value = exact_markers[0]
        if value not in CARRIL_VALUES:
            return _carril_failure(
                CAUSA_CARRIL_FUERA_VOCAB,
                f"linea {line_number} declara '{value or '<vacio>'}'; usa E-ficha? "
                f"No: el vocabulario exacto es {', '.join(CARRIL_VALUES)}",
                value or None,
            )
    else:
        malformed = malformed_markers[0] if malformed_markers else None
        detail = (
            f"linea {malformed[0]} encontrada: {malformed[1]!r}; la clave exacta "
            "debe estar en columna 0"
            if malformed
            else "no se encontro una linea exacta en la cabecera"
        )
        return _carril_failure(CAUSA_CARRIL_AUSENTE, detail, None)

    rows: dict[str, list[tuple[int, str]]] = {f"L{i}": [] for i in range(1, 11)}
    row_pattern = re.compile(r"^\s*\|\s*(L(?:10|[1-9]))\s*\|")
    for line_number, line in enumerate(ficha_text.splitlines(), start=1):
        match = row_pattern.match(line)
        if match is not None:
            cells = [cell.strip() for cell in line.strip().split("|")]
            if cells and cells[0] == "":
                cells.pop(0)
            if cells and cells[-1] == "":
                cells.pop()
            state = cells[1] if len(cells) > 1 else ""
            rows[match.group(1)].append((line_number, state))

    incomplete = next(
        (
            clause
            for clause in (f"L{i}" for i in range(1, 11))
            if len(rows[clause]) != 1 or not rows[clause][0][1]
        ),
        None,
    )
    if incomplete is not None:
        occurrences = rows[incomplete]
        if len(occurrences) == 0:
            detail = f"falta la clausula {incomplete}"
        elif len(occurrences) > 1:
            detail = f"la clausula {incomplete} esta repetida"
        else:
            detail = f"la clausula {incomplete} no tiene celda de estado"
        return _carril_failure(CAUSA_TABLA_L1_L10_INCOMPLETA, detail, value)

    return (
        0,
        [
            "VEREDICTO: CARRIL_FICHA_CONFORME",
            f"{CARRIL_KEY}={value}; tabla L1-L10 completa",
        ],
        value,
        None,
    )


def _is_autor_modelo_placeholder(token: str) -> bool:
    """Comprueba si un componente de ``autor_modelo`` sigue sin fijar.

    Before: ``token`` es un componente textual del valor ``backend|model``.
    During: normaliza espacios y mayusculas para comparar el prefijo canonico.
    After: devuelve ``True`` si el componente empieza por el sentinel placeholder.
    """
    return token.strip().casefold().startswith(AUTOR_MODELO_PLACEHOLDER_PREFIX)


def check_autor_modelo_admission(ficha_text: str) -> tuple[int, list[str]]:
    """Comprueba que ``autor_modelo`` esta fijado para ADMISION.

    Before: ``ficha_text`` contiene una ficha UTF-8 completa, sin escribir
        nada en disco.
    During: recoge las declaraciones exactas de ``autor_modelo`` solo en la
        cabecera, exige una unica forma ``backend|model`` y rechaza cualquier
        placeholder ``POR_FIJAR``.
    After: devuelve ``(0, lineas)`` para un autor fijado o ``(1, lineas)``
        con una causa accionable que tambien referencia ``parse_ficha_models``.
    """
    header_lines: list[str] = []
    for line in ficha_text.splitlines():
        if line.startswith("## "):
            break
        header_lines.append(line)

    values = [
        match.group(1).strip()
        for line in header_lines
        if (match := _AUTOR_MODELO_LINE_RE.match(line)) is not None
    ]
    downstream_reference = "scripts/flight/integrate_ticket.py::parse_ficha_models"
    expected_form = (
        f"la forma esperada es '{AUTOR_MODELO_KEY}: backend|model'; "
        f"esa forma tambien la valida aguas abajo {downstream_reference}"
    )
    if len(values) != 1:
        state = "ausente" if not values else "duplicada"
        return (
            1,
            [
                "VEREDICTO: AUTOR_MODELO_NO_CONFORME",
                f"CAUSA {CAUSA_AUTOR_MODELO_AUSENTE}: clave {AUTOR_MODELO_KEY} "
                f"{state}; fija una unica linea {AUTOR_MODELO_KEY}: backend|model; "
                f"{expected_form}",
            ],
        )

    value = values[0]
    parts = value.split("|")
    malformed = (
        len(parts) != 2
        or any(not part.strip() for part in parts)
        or any(_is_autor_modelo_placeholder(part) for part in parts)
    )
    if malformed:
        return (
            1,
            [
                "VEREDICTO: AUTOR_MODELO_NO_CONFORME",
                f"CAUSA {CAUSA_AUTOR_MODELO_PLACEHOLDER}: {AUTOR_MODELO_KEY}="
                f"{value or '<vacio>'!r} no esta fijado; {expected_form}",
            ],
        )
    return (
        0,
        [
            "VEREDICTO: AUTOR_MODELO_CONFORME",
            f"{AUTOR_MODELO_KEY}={value}",
        ],
    )


def _ficha_family_and_origin(text: str) -> tuple[str, str]:
    """Extrae las claves normalizadas de familia y origen de una ficha.

    Before: ``text`` es el contenido UTF-8 de una ficha.
    During: acepta claves case-insensitive con o sin viñeta ``-``, ``*`` o
        ``+`` y normaliza sus valores según el contrato de admisión.
    After: devuelve ``(familia, origen)``; una clave ausente o vacía es ``""``.
    """
    values: dict[str, str] = {}
    pattern = re.compile(r"^\s*(?:[-*+]\s*)?([^:]+)\s*:\s*(.*?)\s*$")
    for line in text.splitlines():
        match = pattern.fullmatch(line)
        if match is None:
            continue
        key = match.group(1).strip().casefold()
        if key not in {"familia", "origen"} or key in values:
            continue
        raw_value = match.group(2)
        if key == "familia":
            values[key] = (
                raw_value.split(maxsplit=1)[0].casefold() if raw_value.split() else ""
            )
        else:
            values[key] = " ".join(raw_value.split()).casefold()
    return values.get("familia", ""), values.get("origen", "")


def _ficha_nnn(name: str) -> str | None:
    """Devuelve el NNN de un nombre ``FICHA_<ID>.md`` canónico."""
    match = re.fullmatch(r"FICHA_(.+)\.md", name)
    if match is None or not _ticket_id_is_recognized(match.group(1)):
        return None
    return match.group(1).rsplit("-", 1)[-1].rstrip("abcdefghijklmnopqrstuvwxyz")


def check_family_numbering(fichas: dict[str, str]) -> tuple[int, list[str]]:
    """Comprueba la numeración NNN dentro de cada familia y lote.

    Before: ``fichas`` mapea nombres de ficha a su texto completo.
    During: agrupa solo declaraciones no vacías y compara el NNN del ID
        canónico, permitiendo sufijos alfabéticos.
    After: devuelve ``(1, motivos)`` para cada conflicto o ``(0, [])``.
    """
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for name, text in fichas.items():
        nnn = _ficha_nnn(Path(name).name)
        if nnn is None:
            continue
        family, origin = _ficha_family_and_origin(text)
        if family and origin:
            groups.setdefault((family, origin), []).append((name, nnn))

    lines: list[str] = []
    for (family, origin), members in sorted(groups.items()):
        expected = members[0][1]
        if all(nnn == expected for _name, nnn in members):
            continue
        expected_names = [name for name, nnn in members if nnn == expected]
        for name, nnn in members:
            if nnn == expected:
                continue
            lines.extend(
                [
                    "VEREDICTO: NUMERACION_FAMILIA_DIVERGENTE: "
                    f"{name} (NNN {nnn}) y {expected_name} (NNN {expected}) "
                    f"comparten Familia '{family}' y Origen '{origin}'; "
                    f"NNN esperado: {expected}"
                    for expected_name in expected_names
                ]
            )
    return (1, lines) if lines else (0, [])


def _carril_failure(
    cause: str, detail: str, value: str | None
) -> tuple[int, list[str], str | None, str]:
    """Build one actionable carril failure with all public references.

    Before: ``cause`` and ``detail`` identify one structural violation.
    During: compose the stable pilar, contract, and revalidation pointers.
    After: return the fail-closed tuple consumed by both admission paths.
    """
    return (
        1,
        [
            "VEREDICTO: CARRIL_FICHA_NO_CONFORME",
            f"CAUSA {cause}: {detail}; pilar {CARRIL_PILAR}; "
            f"consulta {FICHA_CONTRACT_REL}; revalida con "
            "python scripts/check_backlog_admission.py --check-ficha <ficha>",
        ],
        value,
        cause,
    )


_NORMATIVE_FLT_PREFIXES = (
    "prompts/",
    ".claude/rules/",
    ".agent/rules/common/",
)


def _normative_flt_path(path: str) -> bool:
    """Indica si una ruta de FLT pertenece a la lista normativa del contrato."""
    normalized = path.strip().strip("`*-").rstrip(".,;:)")
    return normalized in {"AGENTS.md", "CLAUDE.md"} or any(
        normalized.startswith(prefix) and normalized.endswith(".md")
        for prefix in _NORMATIVE_FLT_PREFIXES
    )


def _primary_source_trigger(ficha_text: str) -> str | None:
    """Devuelve el disparador PRIMARY_SOURCE_CHECK de una ficha commiteada.

    Before: ``ficha_text`` es la ficha versionada del commit de alta.
    During: reconoce el marcador ``DECISION DE PROCESO:`` o una ruta normativa
        declarada en la seccion exacta ``Files Likely Touched``.
    After: devuelve la causa del disparo o ``None``; no amplia el alcance a
        altas sin marcador ni FLT normativo (limite declarado por WOT-2026-231c).
    """
    if has_decision_marker(ficha_text):
        return "DECISION DE PROCESO:"
    in_flt = False
    for line in ficha_text.splitlines():
        if re.fullmatch(
            r"\s*##\s+(?:\d+[.)]?\s+)?Files Likely Touched\s*",
            line,
            re.IGNORECASE,
        ):
            in_flt = True
            continue
        if in_flt and re.match(r"\s*##\s+", line):
            break
        if in_flt and line.lstrip().startswith(("-", "*")):
            path = (
                line.lstrip()[1:].strip().split()[0]
                if line.lstrip()[1:].strip()
                else ""
            )
            if _normative_flt_path(path):
                return "Files Likely Touched (ruta normativa)"
    return None


_FLT_SCRIPT_RE = re.compile(r"^scripts/[^/]+\.py$")
# Repite SCRIPT_RE de check_counter_budget_gate.py.


def check_flt_scripts_counter(ficha_text: str, root: Path) -> list[str]:
    """Detecta scripts nuevos declarados en FLT sin su contador de pruebas.

    Before: ``ficha_text`` contiene una ficha y ``root`` es la raíz del árbol
        donde debe comprobarse la existencia de las rutas declaradas.
    During: recorre únicamente la sección ``Files Likely Touched`` y recoge
        bullets de scripts Python del primer nivel de ``scripts/`` inexistentes
        en el motor y en ``root``, junto con el contador exacto.
    After: devuelve avisos informativos para candidatos sin contador, sin
        producir nunca un código de salida ni validar otras secciones.
    """
    in_flt = False
    flt_paths: list[str] = []
    for line in ficha_text.splitlines():
        if re.fullmatch(
            r"\s*##\s+(?:\d+[.)]?\s+)?Files Likely Touched\s*",
            line,
            re.IGNORECASE,
        ):
            in_flt = True
            continue
        if in_flt and re.match(r"\s*##\s+", line):
            break
        if in_flt and line.lstrip().startswith(("-", "*")):
            bullet = line.lstrip()[1:].strip()
            path = bullet.split()[0] if bullet else ""
            normalized = path.strip().strip("`*-").rstrip(".,;:)")
            flt_paths.append(normalized)

    counter_path = "tests/unit/test_152b2_link_readers_bom.py"
    if counter_path in flt_paths:
        return []
    return [
        f"AVISO: flt_scripts_sin_contador: {path} declarado en FLT sin {counter_path}"
        for path in flt_paths
        if _FLT_SCRIPT_RE.match(path)
        and not (_MOTOR_ROOT / path).exists()
        and not (root / path).exists()
    ]


def _ficha_id_from_name(name: str) -> str | None:
    """Extrae un ID solo si el nombre completo es una ficha canónica.

    Before: ``name`` es el nombre de una entrada encontrada en un worktree.
    During: aplica ``fullmatch`` a ``FICHA_<ID>.md`` y vuelve a validar el ID
        con ``_ticket_id_is_recognized`` para aceptar la frontera historica y
        detectar tambien sufijos de dos o mas letras.
    After: devuelve el ID completo o ``None`` para cualquier prefijo parcial.
    """
    match = re.fullmatch(r"FICHA_(?P<ticket>.+)\.md", name)
    if match is None:
        return None
    ticket = match.group("ticket")
    return ticket if _ticket_id_is_recognized(ticket) else None


def _same_canonical_path(left: Path, right: Path) -> bool:
    """Compara dos rutas con ``samefile`` y un fallback para entradas nuevas.

    Before: ambas rutas representan artefactos que pueden estar en worktrees
        distintos o uno de ellos puede carecer todavía de inode estable.
    During: resuelve ambas rutas y usa ``samefile`` cuando el sistema puede
        medirlo; si no, compara las rutas canónicas.
    After: devuelve ``True`` solo cuando ambas rutas identifican el mismo
        artefacto medible.
    """
    left_resolved = left.resolve()
    right_resolved = right.resolve()
    try:
        return left_resolved.samefile(right_resolved)
    except (FileNotFoundError, OSError):
        return left_resolved == right_resolved


def _path_is_inside(path: Path, directory: Path) -> bool:
    """Indica si ``path`` pertenece al worktree ``directory``.

    Before: ``path`` y ``directory`` son rutas del mismo sistema de archivos.
    During: resuelve ambas rutas y prueba la relación de descendencia sin
        depender de prefijos textuales.
    After: devuelve ``True`` para el propio directorio o un descendiente.
    """
    try:
        path.resolve().relative_to(directory.resolve())
    except ValueError:
        return False
    return True


def _git_worktree_entries(root: Path) -> list[tuple[Path, str | None]]:
    """Lista worktrees y sus ramas con la salida porcelain de Git.

    Before: ``root`` es el repo motor que debe revelar los worktrees vivos.
    During: ejecuta ``git worktree list --porcelain`` y asocia cada entrada
        ``worktree`` con su línea ``branch`` inmediata.
    After: devuelve rutas canónicas y referencias de rama; propaga el fallo
        de medición para que el caller emita un aviso fail-open.
    """
    output = git(root, "worktree", "list", "--porcelain")
    entries: list[tuple[Path, str | None]] = []
    current_path: Path | None = None
    current_branch: str | None = None
    for line in output.splitlines():
        if line.startswith("worktree "):
            if current_path is not None:
                entries.append((current_path.resolve(), current_branch))
            current_path = Path(line[len("worktree ") :].strip())
            current_branch = None
        elif line.startswith("branch ") and current_path is not None:
            current_branch = line[len("branch ") :].strip()
    if current_path is not None:
        entries.append((current_path.resolve(), current_branch))
    return entries


def _header_values(text: str) -> dict[str, list[str]]:
    """Devuelve claves planas de la cabecera anterior al primer encabezado.

    Before: ``text`` es el contenido UTF-8 de una ficha candidata.
    During: reconoce líneas ``clave: valor`` sin interpretar el cuerpo de la
        ficha como cabecera.
    After: devuelve todos los valores por clave normalizada, preservando el
        valor textual para que los guards puedan exigir terminales exactos.
    """
    values: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("##"):
            break
        key, separator, raw_value = line.partition(":")
        if not separator:
            continue
        values.setdefault(key.strip().casefold(), []).append(raw_value.strip())
    return values


def _has_two_terminal_approves(text: str) -> bool:
    """Comprueba los dos terminales RAW ``APPROVE`` de una ficha histórica.

    Before: ``text`` puede contener cero, una o varias líneas de lentes.
    During: exige exactamente ``lente_1`` y ``lente_2`` con tres campos y el
        tercer campo textual ``APPROVE``.
    After: devuelve ``True`` solo si las dos lentes requeridas están presentes
        y ambas tienen el veredicto terminal aprobado.
    """
    values = _header_values(text)
    verdicts: dict[str, str] = {}
    for key in ("lente_1", "lente_2"):
        declared = values.get(key, [])
        if len(declared) != 1:
            return False
        parts = [part.strip() for part in declared[0].split("|")]
        if len(parts) != 3 or any(not part for part in parts):
            return False
        verdicts[key] = parts[2]
    return verdicts == {"lente_1": "APPROVE", "lente_2": "APPROVE"}


def _has_active_reservation(text: str) -> bool:
    """Detecta la marca de reserva activa en la cabecera de una ficha.

    Before: ``text`` es una ficha candidata o una copia encontrada.
    During: consulta únicamente ``reserva_activa: si`` en la cabecera y no
        trata valores desconocidos como una reserva válida.
    After: devuelve ``True`` solo para la marca afirmativa exacta.
    """
    return _header_values(text).get(RESERVA_ACTIVA_KEY, []) == ["si"]


def _destination_admits_id(destination: Path, ticket: str) -> tuple[bool, list[str]]:
    """Busca el ID como evidencia de admisión en la cola y el archive de D.

    Before: ``destination`` es un directorio D alcanzable y ``ticket`` es un
        ID canónico completo.
    During: lee las dos superficies de backlog existentes y busca el ticket
        con límites de token, sin convertir una mención de prefijo en admisión.
    After: devuelve ``(admitido, avisos)``; un archivo ausente significa que
        no hay evidencia, mientras que un archivo ilegible es no medible.
    """
    pattern = re.compile(rf"(?<![A-Za-z0-9-]){re.escape(ticket)}(?![A-Za-z0-9-])")
    warnings: list[str] = []
    for relative in (DEFAULT_BACKLOG, *DEFAULT_ARCHIVES):
        path = destination / relative
        if not path.exists():
            continue
        try:
            if pattern.search(path.read_text(encoding="utf-8")):
                return True, warnings
        except (OSError, UnicodeDecodeError) as exc:
            warnings.append(
                f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo leer D {path}: {exc}"
            )
    return False, warnings


def _historical_copy_is_excludable(
    text: str, ticket: str, destination: Path | None
) -> tuple[bool, list[str]]:
    """Aplica las tres condiciones AND para excluir una copia histórica.

    Before: ``text`` es una copia del mismo ID y ``destination`` es D si se
        pudo localizar.
    During: exige APPROVE/APPROVE, ausencia de reserva activa y admisión
        verificable del ID en backlog/archive de D.
    After: devuelve ``True`` únicamente cuando las tres condiciones son ciertas;
        cualquier medición incompleta conserva la colisión.
    """
    if destination is None or not _has_two_terminal_approves(text):
        return False, []
    if _has_active_reservation(text):
        return False, []
    return _destination_admits_id(destination, ticket)


def _raise_walk_error(error: OSError) -> None:
    """Propaga un error de ``os.walk`` para conservar el aviso del caller.

    Before: ``error`` describe un fallo de lectura del arbol del worktree.
    During: lo relanza sin convertirlo en una colision ni silenciarlo.
    After: el caller de la exploracion puede emitir
        ``FICHA_ID_SCAN_NO_MEDIBLE`` con el contrato existente.
    """
    raise error


def _ficha_paths_without_pruned_dirs(worktree: Path) -> list[Path]:
    """Recorre fichas sin descender en los tres directorios excluidos.

    Before: ``worktree`` es un worktree elegible cuyo arbol puede contener
        fichas versionadas, sin versionar o symlinks.
    During: usa ``os.walk`` en modo top-down y retira de ``dirnames`` solo
        ``.venv``, ``.git`` y ``node_modules`` antes de seguir descendiendo.
    After: devuelve las rutas que el ``rglob('FICHA_*.md')`` previo habria
        encontrado fuera de esos directorios, propagando errores de lectura.
    """
    paths: list[Path] = []
    for current, dirnames, filenames in os.walk(
        worktree, topdown=True, onerror=_raise_walk_error, followlinks=False
    ):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _FICHA_CENSUS_PRUNED_DIR_NAMES
        )
        paths.extend(
            Path(current) / filename
            for filename in filenames
            if fnmatch.fnmatch(filename, "FICHA_*.md")
        )
    return paths


def _read_design_admission_surfaces(
    destination: Path, ticket: str
) -> tuple[bool, list[str]]:
    """Decide si la cola o archive ya contienen una fila para ``ticket``.

    Before: ``destination`` es un D medible y ``ticket`` es el ID de la ficha.
    During: lee todas las superficies existentes en UTF-8 estricto antes de
        decidir; un fallo de lectura hace que el censo no sea medible.
    After: devuelve ``(True, [])`` si todas se leyeron y alguna tiene la fila;
        ``(False, [])`` si se leyeron y ninguna la tiene; ``(False, avisos)``
        si alguna no se pudo leer, aunque otra tenga la fila.
    """
    contents: list[bytes] = []
    warnings: list[str] = []
    failed = False
    for relative in (DEFAULT_BACKLOG, *DEFAULT_ARCHIVES):
        path = destination / relative
        try:
            if not path.exists():
                continue
            content = path.read_bytes()
            content.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            failed = True
            warnings.append(
                f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo leer D {path}: {exc}"
            )
            continue
        contents.append(content)
    if failed:
        return False, warnings
    return any(ticket in _row_ids_of_content(content) for content in contents), []


def _design_ficha_name_matches(name: str, ticket: str) -> bool:
    """Comprueba la forma exacta de nombre de ficha usada por el censo.

    Before: ``name`` es el nombre de una entrada bajo una carpeta de diseno.
    During: exige el ID completo y permite solo un sufijo separado por ``_``
        o ``.`` antes de ``.md``.
    After: devuelve ``True`` para las tres formas canonicas y ``False`` para
        prefijos parciales o nombres ajenos.
    """
    return (
        re.fullmatch(rf"FICHA_{re.escape(ticket)}(?:_.+|\..+)?\.md", name) is not None
    )


def _design_ficha_groups(
    destination: Path, ticket: str
) -> tuple[dict[tuple[Path, Path | None], list[Path]], list[str]]:
    """Lista grupos de fichas de diseno por vuelo y carpeta de primer nivel.

    Before: ``destination`` es D y ``ticket`` es el ID que se esta censando.
    During: lista vuelos, recorre cada ``diseno`` con el caminador compartido
        y conserva una entrada por grupo de triaje, aunque un vuelo sea
        ilegible.
    After: devuelve grupos y avisos; un vuelo ilegible no impide los demas y
        un D sin carpetas de diseno produce el aviso correspondiente.
    """
    flight_root = destination / ".agent" / "runtime" / "flight"
    try:
        flights = sorted(flight_root.iterdir(), key=lambda path: str(path))
    except FileNotFoundError:
        flights = []
    except OSError as exc:
        return {}, [
            f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo listar flight "
            f"{flight_root}: {exc}"
        ]

    groups: dict[tuple[Path, Path | None], list[Path]] = {}
    warnings: list[str] = []
    had_design_dir = False
    for flight in flights:
        diseno = flight / "diseno"
        try:
            if not diseno.is_dir():
                continue
            had_design_dir = True
            paths = sorted(_ficha_paths_without_pruned_dirs(diseno))
        except OSError as exc:
            warnings.append(
                f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo recorrer {diseno}: {exc}"
            )
            continue
        flight = diseno.parent.resolve()
        for candidate in paths:
            if not _design_ficha_name_matches(candidate.name, ticket):
                continue
            relative = candidate.relative_to(diseno)
            group_folder = (
                None if len(relative.parts) == 1 else diseno / relative.parts[0]
            )
            groups.setdefault((flight, group_folder), []).append(candidate)
    if not had_design_dir and not warnings:
        warnings.append(
            f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no hay carpetas de diseno en "
            f"{flight_root}"
        )
    return groups, warnings


def _design_group_hash_status(
    candidates: list[Path], evaluated_hash: str
) -> tuple[bool, bool, list[str]]:
    """Lee un grupo y determina si contiene una copia de igual huella.

    Before: ``candidates`` son fichas del mismo ID y ``evaluated_hash`` es la
        huella de la ficha evaluada.
    During: lee todas las candidatas en UTF-8 y calcula sus huellas de admision.
    After: devuelve ``(legible, misma_huella, avisos)``; una candidata
        ilegible mantiene el grupo como colisionable.
    """
    readable = True
    same_hash = False
    warnings: list[str] = []
    for candidate in sorted(candidates):
        try:
            candidate_text = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            readable = False
            warnings.append(
                f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo leer {candidate}: {exc}"
            )
            continue
        if calcular_huella_admision(candidate_text) == evaluated_hash:
            same_hash = True
    return readable, same_hash, warnings


def _scan_design_ficha_collisions(
    ficha: Path, ticket: str, destination: Path, ficha_text: str
) -> tuple[list[Path], list[str]]:
    """Censa fichas del mismo ID agrupadas por vuelo y carpeta de triaje.

    Before: ``destination`` es D, ``ficha_text`` es la ficha evaluada y las
        carpetas de vuelo pueden contener borradores sin versionar.
    During: recorre cada ``diseno`` sin entrar en directorios podados, aplica
        las exenciones de grupo y devuelve solo una ruta por grupo restante.
    After: devuelve colisiones y avisos fail-open; un candidato ilegible deja
        a su grupo como colisionable.
    """
    groups, warnings = _design_ficha_groups(destination, ticket)
    if not groups and warnings:
        return [], warnings

    prior_names = {
        value.strip().casefold()
        for raw_value in _header_values(ficha_text).get("borrador_previo", [])
        for value in raw_value.split(",")
        if value.strip()
    }
    evaluated_hash = calcular_huella_admision(ficha_text)
    collisions: list[Path] = []
    for (_flight, group_folder), candidates in sorted(
        groups.items(), key=lambda item: str(item[0])
    ):
        diseno = candidates[0].parent if group_folder is None else group_folder.parent
        if group_folder is None:
            if _same_canonical_path(ficha.parent, diseno):
                continue
        elif _path_is_inside(ficha, group_folder):
            continue
        if group_folder is not None and group_folder.name.casefold() in prior_names:
            continue

        readable, same_hash, group_warnings = _design_group_hash_status(
            candidates, evaluated_hash
        )
        warnings.extend(group_warnings)
        if readable and same_hash:
            continue
        collisions.append(sorted(candidates)[0].resolve())
    return collisions, warnings


def _check_ficha_id_collisions(  # noqa: C901
    ficha: Path, root: Path
) -> tuple[int, list[str]]:
    """Detecta copias activas del mismo ID en worktrees hermanos, D o diseno.

    Before: ``ficha`` es la ficha evaluada, ``root`` es el repo motor y D se
        localiza mediante ``AGENT_PROJECT_ROOT`` cuando está disponible.
    During: excluye la ficha evaluada por ruta canónica, escanea solo ramas
        ``triaje/*``/``implantador/*`` y aplica la exclusión histórica estricta;
        tras las ramas, si D existe y el ID no tiene fila en cola ni archivo,
        mira las carpetas ``diseno`` de los vuelos de D con sus exenciones de
        grupo.
    After: devuelve rc 1 con veredictos mecánicos y rutas para colisiones; los
        fallos de medición producen avisos fail-open sin borrar colisiones.
    """
    ticket = _ficha_id_from_name(ficha.name)
    if ticket is None:
        return 0, []

    warnings: list[str] = []
    collisions: list[Path] = []
    destination: Path | None = None
    raw_destination = os.environ.get("AGENT_PROJECT_ROOT")
    if not raw_destination:
        warnings.append(
            "AVISO: FICHA_ID_SCAN_NO_MEDIBLE: D inalcanzable; "
            "AGENT_PROJECT_ROOT no esta definido"
        )
    else:
        candidate_destination = Path(raw_destination).resolve()
        try:
            if not candidate_destination.is_dir():
                raise OSError("la ruta no es un directorio existente")
        except OSError as exc:
            warnings.append(
                f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: D inalcanzable en "
                f"{candidate_destination}: {exc}"
            )
        else:
            destination = candidate_destination
            destination_ficha = destination / ".agent" / "collaboration" / ficha.name
            try:
                if destination_ficha.is_file() and not _same_canonical_path(
                    ficha, destination_ficha
                ):
                    text = destination_ficha.read_text(encoding="utf-8")
                    excluded, history_warnings = _historical_copy_is_excludable(
                        text, ticket, destination
                    )
                    warnings.extend(history_warnings)
                    if not excluded:
                        collisions.append(destination_ficha.resolve())
            except (OSError, UnicodeDecodeError) as exc:
                warnings.append(
                    f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo leer "
                    f"{destination_ficha}: {exc}"
                )

    try:
        entries = _git_worktree_entries(root)
    except GitTimeoutError:
        raise
    except (MeasurementError, OSError, UnicodeDecodeError) as exc:
        warnings.append(
            f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudieron listar "
            f"worktrees desde {root}: {exc}"
        )
        entries = []

    for worktree, branch in entries:
        if branch is None or not branch.startswith(
            ("refs/heads/triaje/", "refs/heads/implantador/")
        ):
            continue
        if _path_is_inside(ficha, worktree):
            continue
        try:
            paths = sorted(_ficha_paths_without_pruned_dirs(worktree))
        except OSError as exc:
            warnings.append(
                f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo recorrer "
                f"{worktree}: {exc}"
            )
            continue
        for candidate in paths:
            if _ficha_id_from_name(candidate.name) != ticket:
                continue
            if _same_canonical_path(ficha, candidate):
                continue
            try:
                text = candidate.read_text(encoding="utf-8")
                excluded, history_warnings = _historical_copy_is_excludable(
                    text, ticket, destination
                )
                warnings.extend(history_warnings)
            except (OSError, UnicodeDecodeError) as exc:
                warnings.append(
                    f"AVISO: FICHA_ID_SCAN_NO_MEDIBLE: no se pudo leer "
                    f"{candidate}: {exc}"
                )
                excluded = False
            if not excluded:
                collisions.append(candidate.resolve())

    design_collisions: list[Path] = []
    if destination is not None:
        admitted, admission_warnings = _read_design_admission_surfaces(
            destination, ticket
        )
        warnings.extend(admission_warnings)
        if not admitted and not admission_warnings:
            ficha_text = ficha.read_text(encoding="utf-8")
            design_collisions, design_warnings = _scan_design_ficha_collisions(
                ficha, ticket, destination, ficha_text
            )
            warnings.extend(design_warnings)

    unique_collisions = sorted({*collisions, *design_collisions})
    collision_lines = [
        f"VEREDICTO: FICHA_ID_COLISION: {ticket} aparece en {path}"
        for path in unique_collisions
    ]
    if design_collisions:
        collision_lines.append(
            "SALIDA: usa otro numero, o, si es el mismo ticket rehecho, "
            "declara borrador_previo: <carpeta> en la cabecera de la ficha."
        )
    return (1 if unique_collisions else 0), [*warnings, *collision_lines]


def _tree_key(path: str | Path) -> str:
    """Normaliza una ruta para comparar árboles Git.

    Before: ``path`` identifica una ruta de árbol local.
    During: resuelve enlaces simbólicos y aplica la normalización del sistema.
    After: devuelve una clave estable para comparar la misma ruta física.
    """
    return os.path.normcase(os.path.realpath(path))


def _validated_motor_root(repo: Path, given: str) -> Path:
    """Valida que una ruta dada sea un worktree del motor enlazado.

    Before: ``repo`` es el destino y ``given`` procede de ``--motor-root``.
    During: comprueba la carpeta, el enlace del destino, la raíz Git y la lista
        de worktrees sin abrir el árbol enlazado.
    After: devuelve la ruta real validada o lanza ``MeasurementError`` con la
        causa contractual de la primera comprobación que falle.
    """
    if not given.strip():
        raise MeasurementError(f"--motor-root {given!r} no vale: ruta vacia")
    given_real = os.path.realpath(given)
    if not os.path.isdir(given_real):
        raise MeasurementError(f"--motor-root {given!r} no vale: no es una carpeta")
    try:
        from runtime.motor_link import LINK_OK, read_motor_link
    except ImportError as exc:
        raise MeasurementError(
            f"--motor-root {given!r} no vale: no se pudo leer el enlace ({exc})"
        ) from exc
    link = read_motor_link(repo / ".agent" / "config" / "motor_destination_link.json")
    linked = (
        link.data.get("motor_root") if link.state == LINK_OK and link.data else None
    )
    if not isinstance(linked, str) or not linked.strip():
        raise MeasurementError(
            f"--motor-root {given!r} no vale: el enlace del destino no da un motor_root ({link.state})"
        )
    try:
        top = git(Path(given_real), "rev-parse", "--show-toplevel").strip()
    except MeasurementError as exc:
        raise MeasurementError(
            f"--motor-root {given!r} no vale: no es la raiz de un arbol de git ({exc})"
        ) from exc
    if _tree_key(top) != _tree_key(given_real):
        raise MeasurementError(
            f"--motor-root {given!r} no vale: no es la raiz de un arbol de git"
        )
    try:
        listed = {
            _tree_key(path) for path, _branch in _git_worktree_entries(Path(given_real))
        }
    except MeasurementError as exc:
        raise MeasurementError(
            f"--motor-root {given!r} no vale: no pude leer sus worktrees ({exc})"
        ) from exc
    if _tree_key(linked) not in listed:
        raise MeasurementError(
            f"--motor-root {given!r} no vale: su repositorio no incluye el motor_root del enlace en git worktree list"
        )
    return Path(given_real)


def _anota_motor_medido(
    repo: Path, ficha_text: str, motor_dir: Path | None, lines: list[str]
) -> None:
    """Anota el árbol y HEAD usados para medir una cita del motor.

    Before: ``ficha_text`` es la ficha de una alta y ``lines`` es su informe.
    During: limita la anotación a recibos ``repo_motor`` y consulta el HEAD del
        árbol explícito o del enlace, sin repetir la línea en el informe.
    After: añade como máximo una línea ``MOTOR MEDIDO:`` y nunca modifica el
        veredicto.
    """
    if not has_primary_source_receipt(ficha_text):
        return
    if _read_delivery_authority(ficha_text) != "repo_motor":
        return
    if any(line.startswith(MOTOR_MEDIDO_PREFIX) for line in lines):
        return
    tree = motor_dir if motor_dir is not None else _resolve_motor_root(repo)
    if tree is None:
        return
    try:
        head = git(tree, "rev-parse", "HEAD").strip()
    except MeasurementError:
        head = "no medible"
    origin = "argumento" if motor_dir is not None else "enlace"
    lines.append(f"{MOTOR_MEDIDO_PREFIX} {tree} HEAD {head} (origen: {origin})")


def _primary_source_finding(
    repo: Path, alta: dict, lines: list[str], motor_dir: Path | None = None
) -> dict | None:
    """Aplica PRIMARY_SOURCE_CHECK a una alta posterior al cutoff.

    Before: ``alta`` procede de ``audit_range`` y el cutoff apunta al HEAD
        medido del repo_destino al implementar.
    During: lee la ficha del commit de alta, aplica solo los disparadores
        contractuales y valida el recibo contra el mismo repo versionado;
        las altas descendientes de ``REVISION_MOTOR_CUTOFF_SHA`` exigen
        ``revision_motor`` cuando miden ``repo_motor``.
        ``motor_dir=None`` usa el árbol indicado por el enlace del destino.
    After: devuelve un hallazgo verificable o ``None`` si la alta es anterior
        al cutoff o no activa (borrado permitido por contrato).
    """
    commit = alta["commit"]
    if _is_ancestor(repo, commit, PRIMARY_SOURCE_CUTOFF_SHA):
        return None
    if not _is_ancestor(repo, PRIMARY_SOURCE_CUTOFF_SHA, commit):
        return None
    ficha_rel = f".agent/collaboration/FICHA_{alta['id']}.md"
    ficha_content = rev_content(repo, commit, ficha_rel)
    if ficha_content is None:
        return None
    ficha_text = ficha_content.decode("utf-8", errors="replace")
    trigger = _primary_source_trigger(ficha_text)
    if trigger is None:
        return None
    defect = check_artifact(
        ficha_text,
        base_dir=repo,
        mandatory=True,
        revision=commit,
        expected_candidate_id=alta["id"],
        motor_dir=motor_dir,
        require_motor_revision=commit != REVISION_MOTOR_CUTOFF_SHA
        and _is_ancestor(repo, REVISION_MOTOR_CUTOFF_SHA, commit),
    )
    _anota_motor_medido(repo, ficha_text, motor_dir, lines)
    if defect is None:
        verdict = VER_PRIMARY_SOURCE_CONFORME
        reason = f"trigger={trigger}; recibo valido"
    else:
        retroactive_commits = PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS.get(
            alta["id"], ()
        )
        if (
            alta["id"] in PRIMARY_SOURCE_RETROACTIVE_EXEMPT
            and commit[:12] in retroactive_commits
        ):
            verdict = VER_PRIMARY_SOURCE_WARN_RETROACTIVE
            reason = f"trigger={trigger}; {defect}; exencion retroactiva " + (
                "DEC 2794a96d (WOT-2026-576)"
                if alta["id"] in PRIMARY_SOURCE_EXEMPT_DEC_2794A96D
                else (
                    "DEC 5be64f90 (WOT-2026-231r)"
                    if alta["id"] in {"WOT-2026-088p", "WOT-2026-141b"}
                    else (
                        "DEC e0f1a909 (CO-284 2026-12-08)"
                        if alta["id"] in PRIMARY_SOURCE_EXEMPT_DEC_E0F1A909
                        else (
                            "DEC 9556aa2d (WOT-2026-397a)"
                            if alta["id"] in PRIMARY_SOURCE_EXEMPT_DEC_9556AA2D
                            else (
                                "DEC e3d47c4b (WOT-2026-397b)"
                                if alta["id"] in PRIMARY_SOURCE_EXEMPT_DEC_E3D47C4B
                                else (
                                    "DEC e032642c-37f6-4d7c-873b-247010c50aa6 (WOT-2026-397c)"
                                    if alta["id"] in PRIMARY_SOURCE_EXEMPT_DEC_104W
                                    else "DEC ee81f56e (WOT-2026-231f)"
                                )
                            )
                        )
                    )
                )
            )
        else:
            verdict = VER_PRIMARY_SOURCE_NO_CONFORME
            reason = f"trigger={trigger}; {defect}"
    lines.append(
        f"ALTA {alta['id']} en {commit[:12]} -> VEREDICTO: {verdict}: {reason}"
    )
    return {
        "commit": commit[:12],
        "candidato_id": alta["id"],
        "clave": verdict,
        "veredicto": verdict,
        "motivos": [reason],
        "trigger": trigger,
    }


def _c14_finding(repo: Path, alta: dict, cutoff_sha: str, lines: list[str]) -> dict:
    """Mide c-14 para una alta post-corte y devuelve un hallazgo ortogonal.

    Before: ``alta`` contiene ``id`` y ``commit`` producidos por ``audit_range``;
        ``cutoff_sha`` resuelve y es ancestro del HEAD.
    During: localiza la ficha en el commit de alta, valida ``redactada_por`` y,
        para TR, reutiliza ``check_tr_lenses``; solo lee el repositorio.
    After: devuelve un hallazgo con una clave ``LENTES_*`` propia; nunca cambia
        los contadores ni el veredicto del recibo.
    """
    candidate_id = alta["id"]
    commit = alta["commit"]
    if _is_ancestor(repo, commit, cutoff_sha):
        verdict = LENTES_TR_GRANDFATHERED
        reason = f"alta {candidate_id} es ancestro o igual del corte {cutoff_sha[:12]}"
        lines.append(
            f"ALTA {candidate_id} en {commit[:12]} -> VEREDICTO: {verdict} ({reason})"
        )
        return {
            "commit": commit[:12],
            "candidato_id": candidate_id,
            "clave": verdict,
            "veredicto": verdict,
            "motivos": [reason],
            "causa": None,
        }

    ficha_rel = f".agent/collaboration/FICHA_{candidate_id}.md"
    ficha_content = rev_content(repo, commit, ficha_rel)
    if ficha_content is None:
        causa = CAUSA_FICHA_NO_PRESENTE
        reason = (
            f"CAUSA {causa}: la ficha debe viajar en el commit de alta; "
            f"consulta {FICHA_CONTRACT_REL}"
        )
        verdict = LENTES_TR_NO_CONFORME
        lines.append(
            f"ALTA {candidate_id} en {commit[:12]} -> VEREDICTO: {verdict}: {reason}"
        )
        return {
            "commit": commit[:12],
            "candidato_id": candidate_id,
            "clave": verdict,
            "veredicto": verdict,
            "motivos": [reason],
            "causa": causa,
        }

    ficha_text = ficha_content.decode("utf-8", errors="replace")
    ficha_rc, ficha_lines, marker, causa = check_ficha_contract(ficha_text)
    if ficha_rc != 0:
        reason = "; ".join(ficha_lines[1:])
        verdict = LENTES_TR_NO_CONFORME
    elif marker in {"co", "im"}:
        verdict = LENTES_TR_CONFORME
        reason = f"redactada_por={marker} no exige lineas de lentes"
    else:
        try:
            lens_rc, lens_lines = check_tr_lenses(ficha_text)
        except MeasurementError as exc:
            lens_rc, lens_lines = 2, [f"MEDICION_FALLIDA: {exc}"]
        if lens_rc == 0:
            verdict = LENTES_TR_CONFORME
            reason = "ficha TR conforme"
        else:
            verdict = LENTES_TR_NO_CONFORME
            reason = "; ".join(lens_lines)
    lines.append(
        f"ALTA {candidate_id} en {commit[:12]} -> VEREDICTO: {verdict}: {reason}"
    )
    return {
        "commit": commit[:12],
        "candidato_id": candidate_id,
        "clave": verdict,
        "veredicto": verdict,
        "motivos": [reason],
        "causa": causa,
    }


def _run_tr_lenses_cli(parser: argparse.ArgumentParser, ficha: Path | None) -> int:
    """Ejecuta el modo CLI de c-14 y conserva su contrato de salida.

    Before: `ficha` es la ruta pasada con `--ficha`, posiblemente ausente.
    During: valida la ruta, lee UTF-8 y delega en `check_tr_lenses`.
    After: imprime el veredicto y devuelve rc 0/1/2; `parser.error` devuelve
        rc 2 cuando falta la ruta.
    """
    if ficha is None:
        parser.error("--check-tr-lenses exige --ficha <path>")
    try:
        code, lines = check_tr_lenses(ficha.read_text(encoding="utf-8"))
    except (OSError, MeasurementError) as exc:
        print(f"MEDICION_FALLIDA: {exc}")
        return 2
    print("\n".join(lines))
    return code


def _run_ficha_contract_cli(
    parser: argparse.ArgumentParser,
    ficha: Path | None,
    root: Path,
    for_admission: bool = False,
) -> int:
    """Ejecuta el modo CLI del contrato estructural de la ficha.

    Before: ``ficha`` es la ruta pasada con ``--check-ficha``.
    During: lee UTF-8 y delega en los contratos de ``redactada_por`` y
        ``carril``; si el contrato es conforme y el marcador es ``tr``,
        valida c-14 y las restricciones de admisión mediante
        ``check_tr_admission``.
    After: imprime ambos bloques y devuelve el mayor rc 0/1/2.
    """
    if ficha is None:
        parser.error("--check-ficha exige una ruta")
    try:
        text = ficha.read_text(encoding="utf-8")
        aviso_lines = check_flt_scripts_counter(text, root)
        code, contract_lines, marker, _cause = check_ficha_contract(text)
        carril_code, carril_lines, _carril, _carril_cause = check_ficha_carril(text)
        lens_code = 0
        lens_lines: list[str] = []
        if code == 0 and marker == "tr":
            try:
                lens_code, lens_lines = check_tr_admission(text)
            except MeasurementError as exc:
                lens_code, lens_lines = (
                    1,
                    [
                        "VEREDICTO: LENTES_TR_NO_CONFORME",
                        f"MEDICION_FALLIDA: {exc}",
                    ],
                )
            if lens_code == 2 and lens_lines[:1] == [LENTES_TR_SIN_VEREDICTOS_MSG]:
                lens_code = 1
        autor_code = 0
        autor_lines: list[str] = []
        if for_admission:
            autor_code, autor_lines = check_autor_modelo_admission(text)
        ticket_code = 0
        ticket_lines: list[str] = []
        ficha_ticket_id = _ficha_id_from_name(ficha.name)
        if ficha_ticket_id is not None and id_de_mas_de_una_letra(ficha_ticket_id):
            ticket_code = 1
            ticket_lines = [
                f"VEREDICTO: {_ticket_numbering_message(ficha_ticket_id)}; "
                "la ficha no puede representar un alta nueva con doble letra"
            ]
        family_fichas = {
            path.name: path.read_text(encoding="utf-8")
            for path in sorted(ficha.parent.glob("FICHA_*.md"))
        }
        family_code, family_lines = check_family_numbering(family_fichas)
        collision_code, collision_lines = _check_ficha_id_collisions(ficha, root)
    except MeasurementError as exc:
        print(f"MEDICION_FALLIDA: {exc}")
        return 2
    except (OSError, UnicodeDecodeError) as exc:
        print(f"MEDICION_FALLIDA: {exc}")
        return 2
    print(
        "\n".join(
            [
                *aviso_lines,
                *contract_lines,
                *carril_lines,
                *lens_lines,
                *autor_lines,
                *ticket_lines,
                *family_lines,
                *collision_lines,
            ]
        )
    )
    return max(
        code,
        carril_code,
        lens_code,
        autor_code,
        ticket_code,
        family_code,
        collision_code,
    )


def git(repo: Path, *args: str) -> str:
    """Ejecuta git en `repo` y devuelve stdout; MeasurementError si falla."""

    command = ["git", "-C", str(repo), *args]
    try:
        proc = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitTimeoutError(
            f"git {' '.join(args)} excedio el timeout de "
            f"{GIT_COMMAND_TIMEOUT_SECONDS:g}s"
        ) from exc
    if proc.returncode != 0:
        raise MeasurementError(
            f"git {' '.join(args)} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout).strip()[:200]}"
        )
    return proc.stdout


def git_bytes(repo: Path, *args: str) -> bytes:
    """Ejecuta git y devuelve stdout crudo en bytes."""

    command = ["git", "-C", str(repo), *args]
    try:
        proc = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            check=False,
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitTimeoutError(
            f"git {' '.join(args)} excedio el timeout de "
            f"{GIT_COMMAND_TIMEOUT_SECONDS:g}s"
        ) from exc
    if proc.returncode != 0:
        raise MeasurementError(
            f"git {' '.join(args)} rc={proc.returncode}: "
            f"{(proc.stderr or b'').decode('utf-8', 'replace').strip()[:200]}"
        )
    return proc.stdout


def norm_newlines(data: bytes) -> bytes:
    """Normaliza CRLF/CR a LF: misma huella en blob y en working tree."""
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_ids(text: str) -> set[str]:
    """Ids con forma canonica en `text` (borde de palabra)."""
    return set(ID_RE.findall(text)) | set(_MULTI_LETTER_ID_RE.findall(text))


# Ambos layouts reales del repo ponen `Ticket` en celda 1 o celda 2
# (`| Prioridad | Ticket | ... |` vs `| Ticket | Estado | ... |`; medido sobre
# backlog.md + _archive/backlog_done.md, WOT-2026-077a cierre 2026-09-26).
# Nunca cae mas alla: limitar la busqueda a estas dos celdas es lo que evita
# que un ID MENCIONADO en prosa (celda Titulo/Nota) se lea como alta nueva.
_TICKET_CELL_SEARCH_WIDTH = 2


def _id_cells_of_row(body: str) -> set[str]:
    """Ids de la(s) celda(s) de TICKET de una fila, nunca de su prosa.

    Parte la fila en celdas (`_split_row_cells`, respeta pipes escapados) y
    busca forma canonica SOLO en las primeras `_TICKET_CELL_SEARCH_WIDTH`
    celdas. Una mencion de un ID dentro de la celda Titulo/Nota de OTRA fila
    (p.ej. "se decidio no dar de alta WOT-2026-076b") queda fuera adrede: esa
    celda vive fuera de la ventana de busqueda.
    """
    cells = _split_row_cells(body)
    if not cells:
        return set()
    return canonical_ids(" ".join(cells[:_TICKET_CELL_SEARCH_WIDTH]))


def row_line_ids(line: str) -> set[str]:
    """Ids de UNA linea anadida del diff, si tiene forma de fila (`|`)."""
    body = line[1:] if line.startswith("+") else line
    if not body.lstrip().startswith("|"):
        return set()
    return _id_cells_of_row(body)


def _row_ids_of_content(content: bytes) -> set[str]:
    """Ids de todas las filas de un contenido (union de superficies)."""
    ids: set[str] = set()
    for line in norm_newlines(content).decode("utf-8", "replace").splitlines():
        if line.lstrip().startswith("|"):
            ids.update(_id_cells_of_row(line))
    return ids


def rev_content(repo: Path, rev: str, relpath: str) -> bytes | None:
    """Contenido normalizado de `relpath` en `rev`, o None si no resuelve."""

    args = ["show", f"{rev}:{relpath}"]
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo), *args],  # noqa: S607
            capture_output=True,
            check=False,
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitTimeoutError(
            f"git {' '.join(args)} excedio el timeout de "
            f"{GIT_COMMAND_TIMEOUT_SECONDS:g}s"
        ) from exc
    if proc.returncode != 0:
        return None
    return norm_newlines(proc.stdout)


def _surface_mode(recibo_surface: dict) -> str | None:
    """Regla de re-conteo declarada por tipo, o None si el tipo es ajeno."""
    return _TIPO_RECOUNT.get(str(recibo_surface.get("tipo", "")))


def _count_markdown(content: bytes) -> int:
    """Filas que parsea load_backlog_rows sobre contenido materializado."""
    tmp = Path(tempfile.gettempdir()) / f"admission_{_sha(content)[:16]}.md"
    tmp.write_bytes(content)
    try:
        rows, _cov = load_backlog_rows(tmp)
        return len(rows)
    finally:
        tmp.unlink(missing_ok=True)


def _count_lines(content: bytes) -> int:
    return sum(1 for ln in content.split(b"\n") if ln.strip())


def _dir_children_at_rev(repo: Path, rev: str, relpath: str) -> list[tuple[str, bytes]]:
    """Lee los `.md` de un subarbol de Git con un lote de blobs.

    Before: ``repo`` contiene ``rev`` y ``relpath`` identifica el subarbol que
        antes se recorria con un ``git show`` por cada fichero Markdown.
    During: conserva el ``ls-tree`` unico, resuelve los blobs Markdown con
        ``cat-file --batch-check`` y los lee en una unica sesion ``--batch``.
    After: devuelve las mismas rutas en el orden de ``ls-tree`` y su contenido
        normalizado; los paths sin blob resoluble se omiten como hacia
        ``rev_content``.
    """
    out = git(repo, "ls-tree", "-r", rev, "--", relpath)
    paths: list[str] = []
    children: list[tuple[str, bytes]] = []
    for line in out.splitlines():
        if "\t" not in line:
            continue
        _meta, path = line.split("\t", 1)
        child_rel = path.strip()
        if not child_rel.lower().endswith(".md"):
            continue

        paths.append(child_rel)

    if len(paths) == 1:
        # Para un unico fichero, un batch de lectura mantiene el coste de la
        # ruta antigua (ls-tree + show) sin introducir el proceso extra del
        # batch-check; los lotes de varios ficheros usan ambos pasos.
        data = _git_batch(
            repo,
            ["cat-file", "--batch"],
            (f"{rev}:{paths[0]}\n").encode(),
        )
        marker = data.find(b"\n")
        if marker >= 0:
            header = data[:marker].split()
            if len(header) == 3 and header[1] == b"blob":
                size = int(header[2])
                start = marker + 1
                if data[start + size : start + size + 1] == b"\n":
                    children.append(
                        (paths[0], norm_newlines(data[start : start + size]))
                    )
        return children

    contents = _read_blob_specs(repo, [f"{rev}:{path}" for path in paths])
    for child_rel in paths:
        content = contents.get(f"{rev}:{child_rel}")
        if content is not None:
            children.append((child_rel, norm_newlines(content)))
    return children


def _dir_children_on_disk(root: Path, relpath: str) -> list[tuple[str, bytes]]:
    base = root / relpath
    if not base.is_dir():
        return []
    return [
        (child.relative_to(root).as_posix(), norm_newlines(child.read_bytes()))
        for child in sorted(base.rglob("*.md"))
    ]


def _surface_fingerprint(
    repo: Path, relpath: str, rev: str | None, root: Path
) -> tuple[str, int] | None:
    """(huella, fichas_si_dir) de una superficie en la referencia, o None.

    rev=None -> working tree (modo revalidate). Devuelve None si la superficie
    no resuelve en la referencia (queda declarada como sin_pin).
    """
    if rev is None:
        target = root / relpath
        if target.is_file():
            content = norm_newlines(target.read_bytes())
            return _sha(content), 0
        if target.is_dir():
            children = _dir_children_on_disk(root, relpath)
            if not children:
                return None
            blob = "\n".join(f"{p}:{_sha(c)}" for p, c in children)
            return _sha(blob.encode("utf-8")), len(children)
        return None
    content = rev_content(repo, rev, relpath)
    if content is not None:
        return _sha(content), 0
    children = _dir_children_at_rev(repo, rev, relpath)
    if children:
        blob = "\n".join(f"{p}:{_sha(c)}" for p, c in children)
        return _sha(blob.encode("utf-8")), len(children)
    return None


def derive_corpus_sha(
    repo: Path, surfaces: list[dict], rev: str | None, root: Path
) -> tuple[str, list[str], int]:
    """Huella canonica sobre las superficies resolvibles del repo del alta.

    Devuelve (corpus_sha, rutas_sin_pin, reconto_total). El algoritmo es fijo
    y versionado (CORPUS_VERSION); el recibo y el guard derivan IGUAL.
    """
    parts = [CORPUS_VERSION]
    sin_pin: list[str] = []
    reconto = 0
    for surface in sorted(surfaces, key=lambda s: str(s.get("path", ""))):
        relpath = str(surface.get("path", ""))
        if not relpath or str(surface.get("repo", "alta")) != "alta":
            continue
        resolved = _surface_fingerprint(repo, relpath, rev, root)
        if resolved is None:
            sin_pin.append(relpath)
            continue
        huella, _n_children = resolved
        parts.append(f"{surface.get('tipo', '')}\t{relpath}\t{huella}")
        reconto += _recount_surface(repo, surface, rev, root)
    return _sha("\n".join(parts).encode("utf-8")), sin_pin, reconto


def _recount_surface(repo: Path, surface: dict, rev: str | None, root: Path) -> int:
    """Re-conteo mecanico de UNA superficie segun su tipo declarado."""
    mode = _surface_mode(surface)
    relpath = str(surface.get("path", ""))
    if mode is None or not relpath:
        return 0
    if mode == EXT_RECOUNT_INBOX:
        if rev is None:
            return len(_dir_children_on_disk(root, relpath))
        return len(_dir_children_at_rev(repo, rev, relpath))
    if rev is None:
        target = root / relpath
        if not target.is_file():
            return 0
        content = norm_newlines(target.read_bytes())
    else:
        content = rev_content(repo, rev, relpath)
        if content is None:
            return 0
    if mode == EXT_RECOUNT_MARKDOWN:
        return _count_markdown(content)
    return _count_lines(content)


def parse_recibos_from_message(message: str) -> list[tuple[dict | None, str]]:
    """Recibos del mensaje de un commit: [(json_o_None, linea_cruda)]."""
    found: list[tuple[dict | None, str]] = []
    for line in message.splitlines():
        stripped = line.strip()
        if not stripped.startswith(RECIBO_MARKER):
            continue
        raw = stripped[len(RECIBO_MARKER) :].strip()
        try:
            found.append((json.loads(raw), raw))
        except json.JSONDecodeError:
            found.append((None, raw))
    return found


def _added_rows_from_diff(diff: str) -> tuple[list[str], list[str]]:
    """Extrae filas Markdown anadidas y eliminadas de un diff ya obtenido.

    Before: ``diff`` es la salida textual de ``git show`` o ``git diff``.
    During: conserva un unico parser para las filas con forma ``^+|``/``^-|``.
    After: devuelve ``(filas_anadidas, filas_eliminadas)`` sin inspeccionar
        ninguna otra linea del diff.
    """
    added: list[str] = []
    removed: list[str] = []
    for line in diff.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+") and line[1:].lstrip().startswith("|"):
            added.append(line[1:])
        elif line.startswith("-") and line[1:].lstrip().startswith("|"):
            removed.append(line[1:])
    return added, removed


def _staged_backlog_touched(repo: Path) -> bool:
    """Indica si el indice staged contiene el ``backlog.md`` vivo.

    Before: ``repo`` es la raiz del checkout que esta formando un commit.
    During: consulta solo los nombres del indice, sin leer fichas ni el diff.
    After: devuelve ``True`` unicamente cuando Git reporta la ruta canonica.
    """
    paths = git(repo, "diff", "--cached", "--name-only", "--", DEFAULT_BACKLOG)
    return any(
        path.strip().replace("\\", "/") == DEFAULT_BACKLOG
        for path in paths.splitlines()
    )


def _added_rows_of_staged_backlog(repo: Path) -> list[str]:
    """Extrae filas anadidas del ``backlog.md`` que esta staged."""
    diff = git(repo, "diff", "--cached", "--unified=0", "--", DEFAULT_BACKLOG)
    added, _removed = _added_rows_from_diff(diff)
    return added


def _recibo_generation_hint(candidate_id: str, row_text: str = "") -> str:
    """Construye el comando soportado para regenerar un recibo de admision.

    Before: ``candidate_id`` identifica una fila nueva y ``row_text`` puede ser
        la fila exacta extraida del indice staged.
    During: incluye el texto de fila para que el generador pueda calcular la
        huella del candidato; deja el veredicto como decision del autor.
    After: devuelve un comando accionable y explica las formas validas del
        ``--veredicto`` que el autor debe escoger.
    """
    row_value = row_text.rstrip("\r\n")
    row_argument = (
        f" --row-text {json.dumps(row_value, ensure_ascii=False)}" if row_value else ""
    )
    return (
        "python scripts/backlog_db_compare.py --emit-recibo "
        f"--candidato-id {candidate_id} --veredicto NUEVA{row_argument} "
        f"--ficha .agent/collaboration/FICHA_{candidate_id}.md "
        "(si no es un alta nueva, cambia --veredicto NUEVA por "
        "DUPLICADO_DE:ID, ABSORBE_A:ID o VINCULADA_A:ID, SIN los simbolos "
        "< >, que un shell interpretaria como redireccion)"
    )


def _read_staged_ficha(repo: Path, ficha_relpath: str) -> tuple[str | None, str | None]:
    """Lee una ficha desde el indice, devolviendo un error legible si falta.

    Before: ``ficha_relpath`` es una ruta relativa versionada del checkout.
    During: usa ``git show :<ruta>`` y captura el fallo de blob ausente.
    After: devuelve ``(texto, None)`` si la ficha esta staged o
        ``(None, motivo)`` si no puede leerse desde el indice.
    """
    try:
        return git(repo, "show", f":{ficha_relpath}"), None
    except (OSError, MeasurementError, UnicodeDecodeError) as exc:
        return None, str(exc)


def check_commit_local(  # noqa: C901
    repo: Path,
    message_file: Path,
    *,
    message: str | None = None,
) -> int:
    """Comprueba la admision local del commit que esta en preparacion.

    Before: ``repo`` es un checkout Git y ``message_file`` es el fichero que
        Git entrega al hook ``commit-msg``; el commit aun no tiene SHA.
    During: sale pronto si el indice no toca ``backlog.md``; si lo toca,
        parsea solo filas staged, casa cada id con un recibo del mensaje,
        valida sus campos y contrasta la ficha staged mediante
        ``check_ficha_contract``.
    After: imprime un veredicto accionable y devuelve 0 si todas las filas
        pasan, 1 por rechazo mecanico o 2 por fallo de medicion/lectura.
        Nunca ejecuta ``audit_range`` ni barre commits anteriores.
    """
    try:
        if not _staged_backlog_touched(repo):
            print("SKIP: el commit staged no toca .agent/collaboration/backlog.md")
            return 0
        added_rows = _added_rows_of_staged_backlog(repo)
        candidate_rows = {
            candidate_id: row
            for row in added_rows
            for candidate_id in row_line_ids(row)
        }
        candidate_ids = set(candidate_rows)
        head_content = rev_content(repo, "HEAD", DEFAULT_BACKLOG)
        existing_ids = (
            _row_ids_of_content(head_content) if head_content is not None else set()
        )
        candidate_ids = sorted(candidate_ids - existing_ids)
        if not candidate_ids:
            print("RECIBO_COHERENTE: no hay filas de backlog con id canonico anadidas")
            return 0
        commit_message = (
            message if message is not None else message_file.read_text(encoding="utf-8")
        )
    except (OSError, MeasurementError, UnicodeDecodeError) as exc:
        print(f"MEDICION_FALLIDA: {exc}")
        return 2

    parsed_receipts = parse_recibos_from_message(commit_message)
    failures: list[str] = []
    for candidate_id in candidate_ids:
        if id_de_mas_de_una_letra(candidate_id):
            failures.append(
                f"VEREDICTO: {_ticket_numbering_message(candidate_id)} para "
                f"{candidate_id}: las altas nuevas usan una sola letra; no se "
                "emite recibo para este ID."
            )
            continue
        recibo = _recibo_de_candidato(candidate_id, {}, parsed_receipts)
        if recibo is None:
            causa, explicacion = _causa_sin_recibo(parsed_receipts)
            detalle = (
                "falta BACKLOG-ADMISSION-RECIBO en el mensaje del commit "
                f"(causa={causa})"
                if causa == CAUSA_SIN_MARCADOR
                else f"{explicacion} (causa={causa})"
            )
            failures.append(
                f"VEREDICTO: {VER_SIN_RECIBO} para {candidate_id}: "
                f"{detalle}. "
                "Genera el recibo con: "
                f"{_recibo_generation_hint(candidate_id, candidate_rows[candidate_id])}"
            )
            continue

        recibo_issues = _check_recibo_fields(recibo)
        if recibo_issues:
            detail = "; ".join(recibo_issues)
            failures.append(
                f"VEREDICTO: {VER_INCOHERENTE} para {candidate_id}: {detail}. "
                "Genera el recibo con: "
                f"{_recibo_generation_hint(candidate_id, candidate_rows[candidate_id])}"
            )
            continue

        ficha_relpath = f".agent/collaboration/FICHA_{candidate_id}.md"
        ficha_text, ficha_error = _read_staged_ficha(repo, ficha_relpath)
        if ficha_error is not None or ficha_text is None:
            failures.append(
                f"VEREDICTO: FICHA_NO_PRESENTE para {candidate_id}: {ficha_relpath} "
                f"({ficha_error or 'blob staged vacio'}). Genera el recibo con: "
                f"{_recibo_generation_hint(candidate_id, candidate_rows[candidate_id])}"
            )
            continue
        ficha_rc, ficha_lines, _marker, causa = check_ficha_contract(ficha_text)
        if ficha_rc != 0:
            detail = "; ".join(ficha_lines[1:]) or str(causa or "ficha no conforme")
            failures.append(
                f"VEREDICTO: {causa or 'FICHA_CONTRATO_NO_CONFORME'} para "
                f"{candidate_id}: {detail}. Genera el recibo con: "
                f"{_recibo_generation_hint(candidate_id, candidate_rows[candidate_id])}"
            )
            continue
        if (
            _is_ancestor(repo, PRIMARY_SOURCE_CUTOFF_SHA, "HEAD")
            and _primary_source_trigger(ficha_text) is not None
            and _read_delivery_authority(ficha_text) == "repo_motor"
        ):
            defect = check_artifact(
                ficha_text,
                base_dir=repo,
                mandatory=True,
                expected_candidate_id=candidate_id,
                require_motor_revision=True,
                require_ancestor=False,
            )
            if defect is not None:
                failures.append(
                    f"VEREDICTO: {VER_PRIMARY_SOURCE_NO_CONFORME} para "
                    f"{candidate_id}: {defect}"
                )
                continue
        print(f"VEREDICTO: {VER_COHERENTE} (commit-local) para {candidate_id}")

    if failures:
        print("\n".join(failures))
        return 1
    return 0


def _load_recibo_file(path: Path) -> list[dict | None]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return list(data)
    return [data]


def _check_recibo_identity(recibo: dict) -> list[str]:
    """Campos de identidad: version, candidato canonico, sha de la fila."""
    issues: list[str] = []
    if recibo.get("recibo_version") != RECIBO_VERSION:
        issues.append(f"recibo_version != {RECIBO_VERSION}")
    cid = recibo.get("candidato_id")
    if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
        issues.append("candidato_id no canonico")
    if isinstance(cid, str) and id_de_mas_de_una_letra(cid):
        issues.append(_ticket_numbering_message(cid))
    if not isinstance(recibo.get("candidato_contenido_sha"), str) or not recibo.get(
        "candidato_contenido_sha"
    ):
        issues.append("candidato_contenido_sha ausente")
    return issues


def _check_recibo_corpus(recibo: dict) -> list[str]:
    """Superficies declaradas: forma, tipo recontable y entradas enteras."""
    issues: list[str] = []
    corpus = recibo.get("corpus")
    if not isinstance(corpus, list) or not corpus:
        return ["corpus vacio o ausente"]
    for surface in corpus:
        if not isinstance(surface, dict) or not surface.get("path"):
            issues.append("superficie de corpus sin path")
            break
        if _surface_mode(surface) is None and str(surface.get("repo")) == "alta":
            issues.append(f"tipo de superficie no recontable: {surface.get('tipo')}")
            break
        n = surface.get("entradas") if isinstance(surface, dict) else None
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            issues.append("superficie de corpus sin entradas entero")
            break
    return issues


def _check_recibo_metrica(recibo: dict) -> list[str]:
    """Algoritmo, umbral y entradas_censadas contra las constantes del contrato."""
    issues: list[str] = []
    if recibo.get("algoritmo") != ALGORITMO_REQUERIDO:
        issues.append(
            f"algoritmo {recibo.get('algoritmo')!r} != {ALGORITMO_REQUERIDO!r}"
        )
    umbral = recibo.get("umbral")
    if not isinstance(umbral, (int, float)) or isinstance(umbral, bool):
        issues.append("umbral no numerico")
    elif abs(float(umbral) - UMBRAL_REQUERIDO) > 1e-9:
        issues.append(f"umbral {umbral} != {UMBRAL_REQUERIDO}")
    entradas = recibo.get("entradas_censadas")
    if not isinstance(entradas, int) or isinstance(entradas, bool) or entradas < 0:
        issues.append("entradas_censadas no entero >= 0")
    return issues


def _check_recibo_propuesta(recibo: dict) -> list[str]:
    """Propuesta semantica (F2.5) y vecinos (F2.6): forma, nunca semantica."""
    issues: list[str] = []
    entradas = recibo.get("entradas_censadas")
    propuesta = recibo.get("veredicto_propuesta")
    if (
        not isinstance(propuesta, dict)
        or propuesta.get("tipo") not in VALID_PROPUESTA_TIPOS
    ):
        issues.append("veredicto_propuesta.tipo invalido")
    elif propuesta.get("tipo") in SEMANTIC_TIPOS:
        ids = propuesta.get("ids")
        if not isinstance(ids, list) or not ids:
            issues.append(f"propuesta {propuesta.get('tipo')} sin ids")
        elif any(not isinstance(i, str) or not ID_RE.fullmatch(i) for i in ids):
            issues.append("propuesta con ids no canonicos")
    vecinos = recibo.get("vecinos")
    if not isinstance(vecinos, list):
        issues.append("vecinos ausente")
    else:
        if isinstance(entradas, int) and entradas >= 2 and not vecinos:
            issues.append("vecinos vacio con entradas_censadas >= 2")
        for vecino in vecinos:
            if not isinstance(vecino, dict) or not vecino.get("id"):
                issues.append("vecino sin id")
                break
            score = vecino.get("score")
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                issues.append("vecino con score no numerico")
                break
    return issues


def _check_recibo_suma_interna(recibo: dict) -> list[str]:
    """Coherencia interna (D3): suma de entradas por superficie == censadas."""
    corpus = recibo.get("corpus")
    entradas = recibo.get("entradas_censadas")
    if not isinstance(corpus, list) or not isinstance(entradas, int):
        return []
    total = 0
    for surface in corpus:
        n = surface.get("entradas") if isinstance(surface, dict) else None
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            return []
        total += n
    if total != entradas:
        return [
            f"suma de entradas por superficie ({total}) != entradas_censadas ({entradas})"
        ]
    return []


def _check_recibo_fields(recibo: dict) -> list[str]:
    """Campos obligatorios y forma; lista de motivos (vacio = conforme)."""
    issues: list[str] = []
    if not isinstance(recibo.get("corpus_sha"), str) or not recibo.get("corpus_sha"):
        issues.append("corpus_sha ausente")
    issues.extend(_check_recibo_identity(recibo))
    issues.extend(_check_recibo_corpus(recibo))
    issues.extend(_check_recibo_metrica(recibo))
    issues.extend(_check_recibo_propuesta(recibo))
    issues.extend(_check_recibo_suma_interna(recibo))
    return issues


def _added_rows_of_commit(
    repo: Path, sha: str, surfaces: list[str]
) -> tuple[list[str], list[str]]:
    """(filas anadidas, filas eliminadas) del commit para las superficies."""
    diff = git(repo, "show", "--format=", "--unified=0", sha, "--", *surfaces)
    return _added_rows_from_diff(diff)


def _touched_paths(repo: Path, sha: str) -> set[str]:
    out = git(repo, "show", "--format=", "--name-only", sha)
    return {
        line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()
    }


def _externo_paths(recibo: dict) -> list[str]:
    """Rutas de superficies repo:externo declaradas (LIMIT: no re-contadas)."""
    return sorted(
        str(s.get("path", ""))
        for s in recibo.get("corpus", [])
        if isinstance(s, dict) and str(s.get("repo")) == "externo" and s.get("path")
    )


def _alta_entradas_declaradas(surfaces: list[dict]) -> int:
    """Suma de entradas declaradas de las superficies del repo del alta."""
    return sum(
        s.get("entradas") for s in surfaces if str(s.get("repo", "alta")) == "alta"
    )


def _audit_revalidate(repo: Path, recibo: dict) -> tuple[int, list[str], list[dict]]:
    """Modo consumidor (D5): contraste contra el corpus ACTUAL del working tree."""
    lines: list[str] = []
    issues = _check_recibo_fields(recibo)
    sin_pin: list[str] = []
    if not issues:
        surfaces_declared = [s for s in recibo.get("corpus", []) if isinstance(s, dict)]
        corpus_sha, sin_pin, reconto = derive_corpus_sha(
            repo, surfaces_declared, None, repo
        )
        alta_entradas = _alta_entradas_declaradas(surfaces_declared)
        if reconto != alta_entradas:
            issues.append(
                f"re-conteo actual ({reconto}) != entradas declaradas del "
                f"repo del alta ({alta_entradas})"
            )
        if corpus_sha != recibo.get("corpus_sha"):
            issues.append(
                "corpus actual difiere del recibo: REHACE EL BARRIDO "
                "(el corpus censado ya no es el corpus vivo)"
            )
    if sin_pin:
        lines.append(f"superficies declaradas sin pin mecanico: {', '.join(sin_pin)}")
    externo = _externo_paths(recibo)
    if externo:
        lines.append(
            f"superficies externas NO_RECONTADA (LIMIT declarado): {', '.join(externo)}"
        )
    if issues:
        lines.append(
            f"VEREDICTO: {VER_INCOHERENTE} (revalidate) para {recibo.get('candidato_id')}"
        )
        lines.extend(f"  - {i}" for i in issues)
        finding = {
            "candidato_id": recibo.get("candidato_id"),
            "veredicto": VER_INCOHERENTE,
            "motivos": issues,
        }
        return 1, lines, [finding]
    lines.append(
        f"VEREDICTO: {VER_COHERENTE} (revalidate) para {recibo.get('candidato_id')}"
    )
    return 0, lines, []


def _concurrencia_de(
    raw_id: str, issues: list[str], altas_procesadas: list[dict], declared: list[dict]
) -> tuple[bool, list[str]]:
    """Regla determinista D6. Devuelve (es_concurrente, motivos_anadidos).

    (a) reintroduccion de un id ya anadido por una alta anterior CON recibo;
    (b) corpus que no re-deriva Y solape de superficies con una alta anterior.
    Mutar `issues` es intencional: los motivos viajan en el veredicto.
    """
    corpus_no_re_deriva = any("corpus_sha no re-deriva" in issue for issue in issues)
    declared_paths = {str(s.get("path", "")) for s in declared if isinstance(s, dict)}
    for prev in altas_procesadas:
        if prev["id"] == raw_id and prev.get("recibo"):
            issues.append(
                f"reintroduccion del id {raw_id} ya anadido con recibo "
                f"por {prev['commit'][:12]}"
            )
            return True, issues
        solape = prev["touched"] & declared_paths
        if solape and corpus_no_re_deriva:
            issues.append(
                f"la alta anterior {prev['commit'][:12]} toco superficies declaradas: "
                f"{', '.join(sorted(solape))}"
            )
            return True, issues
    return False, issues


def _veredicto_con_recibo(
    repo: Path,
    sha: str,
    raw_id: str,
    added: list[str],
    subject: str,
    recibo: dict,
    altas_procesadas: list[dict],
) -> tuple[list[str], dict, dict]:
    """Veredicto de UNA alta con recibo: (lineas, hallazgo, registro_alta).

    Contraste fail-closed (D3): campos, re-conteo externo en la revision padre,
    corpus_sha re-derivado, sha de la fila y concurrencia determinista (D6).
    Para un merge, deriva el corpus contra TODOS los padres, ordenados por SHA,
    y acepta el recibo solo si entradas y `corpus_sha` coinciden conjuntamente
    con el estado pre-alta de ALGUNO de ellos. No depende del orden de padres,
    de una heuristica sobre ids ni de `PYTHONHASHSEED`; `_parent_row_ids` usa
    exactamente el mismo conjunto determinista de revisiones, por lo que la
    deteccion de reintroducciones y la del baseline no pueden divergir.
    El re-conteo y el `corpus_sha` se diagnostican por SEPARADO (cada issue
    solo se anade si SU propia condicion falla en TODOS los padres); si cada
    uno coincide pero con un padre DISTINTO, se anade un tercer issue propio
    en vez de reutilizar el mensaje de `corpus_sha`, que seria falso en ese
    caso. La aceptacion del recibo sigue exigiendo que AMBAS condiciones
    coincidan contra el MISMO padre (`receipt_matches`).
    """
    candidate_line = next((r for r in added if raw_id in row_line_ids(r)), "")
    content_sha = _sha(candidate_line.rstrip("\r\n").encode("utf-8"))
    issues = _check_recibo_fields(recibo)
    sin_pin: list[str] = []
    if not issues:
        declared = [s for s in recibo.get("corpus", []) if isinstance(s, dict)]
        parent_revisions = _parent_revisions(repo, sha)
        baselines = [
            derive_corpus_sha(repo, declared, parent, repo)
            for parent in parent_revisions
        ]
        sin_pin = sorted(
            {path for _corpus, paths, _count in baselines for path in paths}
        )
        alta_entradas = _alta_entradas_declaradas(declared)
        count_ok_any = any(
            reconto == alta_entradas for _corpus, _paths, reconto in baselines
        )
        sha_ok_any = any(
            corpus_sha == recibo.get("corpus_sha")
            for corpus_sha, _paths, _reconto in baselines
        )
        receipt_matches = any(
            reconto == alta_entradas and corpus_sha == recibo.get("corpus_sha")
            for corpus_sha, _paths, reconto in baselines
        )
        if not count_ok_any:
            issues.append(
                f"re-conteo en la revision padre ({baselines[0][2]}) != entradas "
                f"declaradas del repo del alta ({alta_entradas})"
            )
        if not sha_ok_any:
            issues.append("corpus_sha no re-deriva en la revision padre del alta")
        if count_ok_any and sha_ok_any and not receipt_matches:
            issues.append(
                "re-conteo y corpus_sha coinciden cada uno con un padre distinto: "
                "el recibo no re-deriva conjuntamente contra NINGUN padre"
            )
        if recibo.get("candidato_contenido_sha") != content_sha:
            issues.append("candidato_contenido_sha no coincide con la fila anadida")
        concurrente, issues = _concurrencia_de(
            raw_id, issues, altas_procesadas, declared
        )
    else:
        concurrente = False
    lines: list[str] = []
    if sin_pin:
        lines.append(f"superficies declaradas sin pin mecanico: {', '.join(sin_pin)}")
    veredicto = (
        (VER_CONCURRENTE if concurrente else VER_INCOHERENTE)
        if issues
        else VER_COHERENTE
    )
    lines.append(f"ALTA {raw_id} en {sha[:12]} '{subject}' -> VEREDICTO: {veredicto}")
    lines.extend(f"  - {issue}" for issue in issues)
    externo = _externo_paths(recibo)
    if externo:
        lines.append(
            "  superficies externas NO_RECONTADA (LIMIT declarado): "
            f"{', '.join(externo)}"
        )
    finding = {
        "commit": sha[:12],
        "candidato_id": raw_id,
        "veredicto": veredicto,
        "motivos": issues,
    }
    registro = {
        "commit": sha,
        "id": raw_id,
        "veredicto": veredicto,
        "recibo": True,
    }
    return lines, finding, registro


def _commit_parents(repo: Path, sha: str) -> list[str]:
    """SHAs de los padres de `sha`, en orden (1 para commit normal, 2+ para merge)."""
    out = git(repo, "log", "-1", "--format=%P", sha).strip()
    return out.split() if out else []


def _parent_revisions(repo: Path, sha: str) -> tuple[str, ...]:
    """Revisions pre-alta completas y ordenadas de forma determinista.

    Before: ``sha`` identifica un commit auditable y ``repo`` es su Git.
    During: recoge todos los padres reales; si el commit no los expone, usa el
        fallback historico ``sha^`` y ordena lexicograficamente las revisiones.
    After: devuelve el mismo conjunto estable para el baseline del corpus y
        para la union de ids, sin depender del orden de Git ni de hashes Python.
    """
    parents = _commit_parents(repo, sha) or [f"{sha}^"]
    return tuple(sorted(parents))


def _parent_row_ids(repo: Path, sha: str, surfaces: list[str]) -> set[str]:
    """Ids presentes en la UNION de superficies en los padres del sha.

    MERGE-AWARE (WOT-2026-coordinacion-nocturna, medido 2026-10-24): `sha^`
    resuelve SIEMPRE al PRIMER padre, tambien en un merge commit de 2+
    padres. Un id ya admitido con recibo coherente en la rama del SEGUNDO
    padre (p.ej. un merge que incorpora historia de otra rama ya mergeada a
    origin/main) aparecia marcado "nuevo" en el commit de merge -- SIN
    recibo propio, porque el merge no es quien lo admitio -- y el guard lo
    reportaba como SIN_RECIBO. Medido con el merge real `952328d64f84`
    ("Merge origin/main ... into vuelo-sin-limite-20261023"): sus dos
    padres son `5715f447` y `0833e4048ddd`; `WOT-2026-120a`/`WOT-2026-120c`
    ya existian en `0833e4048ddd` (con recibo coherente en commits
    anteriores de esa misma rama) pero no en `5715f447` -- `sha^` solo ve
    el primero y los reporta como alta nueva sin recibo. La union de TODOS
    los padres es el conjunto correcto de "lo que ya existia antes de que
    este commit decidiera nada": para un commit normal (1 padre) el
    resultado es identico al anterior (no hay regresion).
    """
    ids: set[str] = set()
    for parent in _parent_revisions(repo, sha):
        for surface in surfaces:
            content = rev_content(repo, parent, surface)
            if content is not None:
                ids |= _row_ids_of_content(content)
    return ids


def _recibo_de_candidato(
    raw_id: str,
    recibo_files: dict[str, dict],
    msg_recibos: list[tuple[dict | None, str]],
) -> dict | None:
    """Recibo del candidato: fichero --recibo-file o mensaje del commit."""
    recibo = recibo_files.get(raw_id)
    if recibo is not None:
        return recibo
    for parsed, _raw in msg_recibos:
        if isinstance(parsed, dict) and parsed.get("candidato_id") == raw_id:
            return parsed
    return None


def _causa_sin_recibo(msg_recibos: list[tuple[dict | None, str]]) -> tuple[str, str]:
    """Deriva la causa concreta de una alta sin recibo resoluble.

    Before: ``msg_recibos`` es exactamente la salida de
        ``parse_recibos_from_message`` para el mensaje del commit.
    During: prioriza JSON roto sobre candidatos ajenos y conserva el primer
        ``candidato_id`` valido en orden de aparicion, sin consultar ficheros.
    After: devuelve ``(codigo, explicacion)`` para el diagnostico de
        ``SIN_RECIBO``.
    """
    if not msg_recibos:
        return (
            CAUSA_SIN_MARCADOR,
            "sin marcador BACKLOG-ADMISSION-RECIBO en el mensaje",
        )
    if any(parsed is None for parsed, _raw in msg_recibos):
        return CAUSA_JSON_NO_PARSEA, "el recibo esta presente pero no parsea como JSON"
    for parsed, _raw in msg_recibos:
        if not isinstance(parsed, dict):
            continue
        candidato_id = parsed.get("candidato_id")
        if isinstance(candidato_id, str) and candidato_id:
            return (
                CAUSA_CANDIDATO_AJENO,
                f"el recibo declara otro candidato_id {candidato_id!r}",
            )
    return CAUSA_CANDIDATO_AJENO, "el recibo no declara candidato_id"


def _registrar_sin_recibo(
    lines: list[str],
    findings: list[dict],
    altas_procesadas: list[dict],
    sha: str,
    raw_id: str,
    subject: str,
    touched: set[str],
    grandfathered: bool = False,
    *,
    causa: tuple[str, str],
) -> None:
    """Alta sin recibo: linea por-alta, hallazgo y registro sin recibo.

    Si `grandfathered` es True, degrada a WARN_GRANDFATHERED citando el censo
    17/30 (57%) de altas historicas sin recibo; el veredicto global no falla y
    ``causa`` se ignora. En el camino no grandfathered, ``causa`` es obligatoria
    y debe proceder de ``_causa_sin_recibo``.
    """
    if grandfathered:
        veredicto = VER_WARN_GRANDFATHERED
        lines.append(
            f"ALTA {raw_id} en {sha[:12]} '{subject}' -> VEREDICTO: {veredicto} "
            f"(grandfathered pre-cutoff; censo 17/30 (57%) sin recibo)"
        )
        findings.append(
            {
                "commit": sha[:12],
                "candidato_id": raw_id,
                "veredicto": veredicto,
                "motivos": [
                    f"alta de id nuevo {raw_id} en '{subject}' sin recibo de barrido; "
                    "degradada a WARN_GRANDFATHERED (commit ancestro del cutoff SHA; "
                    "censo 17/30 (57%) sin recibo)"
                ],
            }
        )
        altas_procesadas.append(
            {
                "commit": sha,
                "id": raw_id,
                "touched": touched,
                "veredicto": veredicto,
                "recibo": False,
                "grandfathered": True,
            }
        )
    else:
        causa_codigo, causa_texto = causa
        motivo = (
            f"alta de id nuevo {raw_id} en '{subject}' sin recibo de barrido; "
            f"causa={causa_codigo}: {causa_texto}"
        )
        lines.append(
            f"ALTA {raw_id} en {sha[:12]} '{subject}' -> VEREDICTO: "
            f"{VER_SIN_RECIBO} (causa={causa_codigo})"
        )
        findings.append(
            {
                "commit": sha[:12],
                "candidato_id": raw_id,
                "veredicto": VER_SIN_RECIBO,
                "motivos": [motivo],
            }
        )
        altas_procesadas.append(
            {
                "commit": sha,
                "id": raw_id,
                "touched": touched,
                "veredicto": VER_SIN_RECIBO,
                "recibo": False,
            }
        )


def _broken_recibo_findings(
    sha: str, msg_recibos: list[tuple[dict | None, str]]
) -> list[dict]:
    """Hallazgos por recibo en mensaje que no parsea como JSON (fail-closed)."""
    n_broken = sum(1 for parsed, _raw in msg_recibos if parsed is None)
    if not n_broken:
        return []
    return [
        {
            "commit": sha[:12],
            "veredicto": VER_INCOHERENTE,
            "motivos": ["recibo en mensaje no parsea como JSON"] * n_broken,
        }
    ]


def _recibos_huerfanos(
    sha: str,
    subject: str,
    msg_recibos: list[tuple[dict | None, str]],
    nuevos: set[str],
    pids: set[str],
    findings: list[dict],
) -> list[dict]:
    """Recibos sin alta nueva detectable en el commit: segunda alta concurrente."""
    hallazgos: list[dict] = []
    for parsed, _raw in msg_recibos:
        if not isinstance(parsed, dict):
            continue
        cid = parsed.get("candidato_id")
        if not isinstance(cid, str) or cid in nuevos or cid in pids:
            continue
        ya = any(
            f["candidato_id"] == cid and f["veredicto"] == VER_CONCURRENTE
            for f in findings
        )
        if not ya:
            hallazgos.append(
                {
                    "commit": sha[:12],
                    "candidato_id": cid,
                    "veredicto": VER_CONCURRENTE,
                    "motivos": [
                        f"recibo de {cid} en '{subject}' sin alta nueva detectable: "
                        "el id ya existia en la revision padre (segunda alta concurrente)"
                    ],
                }
            )
    return hallazgos


def _is_ancestor(repo: Path, maybe_ancestor: str, commit: str) -> bool:
    """Verifica si `maybe_ancestor` es ancestro de `commit` en `repo`."""
    try:
        _proc = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "-C",
                str(repo),
                "merge-base",
                "--is-ancestor",
                maybe_ancestor,
                commit,
            ],
            capture_output=True,
            check=False,
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
        return _proc.returncode == 0
    except subprocess.TimeoutExpired as exc:
        raise GitTimeoutError(
            "git merge-base --is-ancestor excedio el timeout de "
            f"{GIT_COMMAND_TIMEOUT_SECONDS:g}s"
        ) from exc
    except (subprocess.SubprocessError, OSError):
        return False


def _git_batch(repo: Path, args: list[str], stdin: bytes) -> bytes:
    """`git <args>` con `stdin`; MeasurementError si falla (proceso unico)."""
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo), *args],  # noqa: S607
            input=stdin,
            capture_output=True,
            check=False,
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitTimeoutError(
            f"git {' '.join(args)} excedio el timeout de "
            f"{GIT_COMMAND_TIMEOUT_SECONDS:g}s"
        ) from exc
    if proc.returncode != 0:
        raise MeasurementError(
            f"git {' '.join(args)} rc={proc.returncode}: "
            f"{(proc.stderr or b'').decode('utf-8', 'replace').strip()[:200]}"
        )
    return proc.stdout


def _read_blob_specs(repo: Path, specs: list[str]) -> dict[str, bytes]:
    """Resuelve y lee varios blobs mediante las dos sesiones batch de Git.

    Before: ``specs`` contiene referencias ``rev:path`` que deben resolverse
        dentro del repositorio indicado.
    During: ``cat-file --batch-check`` resuelve los object ids y una unica
        sesion ``cat-file --batch`` lee los blobs resueltos, deduplicados.
    After: devuelve el contenido crudo por spec; referencias ausentes o que no
        sean blobs quedan fuera, y los errores de protocolo fallan cerrados.
    """
    if not specs:
        return {}
    checked = _git_batch(
        repo,
        ["cat-file", "--batch-check"],
        ("\n".join(specs) + "\n").encode("utf-8"),
    ).decode("utf-8", "replace")
    answers = checked.splitlines()
    if len(answers) != len(specs):
        raise MeasurementError("cat-file --batch-check devolvio filas de menos")

    sha_by_spec: dict[str, str] = {}
    for spec, answer in zip(specs, answers, strict=True):
        fields = answer.split()
        if len(fields) == 3 and fields[1] == "blob":
            sha_by_spec[spec] = fields[0]
    if not sha_by_spec:
        return {}

    data = _git_batch(
        repo,
        ["cat-file", "--batch"],
        ("\n".join(sorted(set(sha_by_spec.values()))) + "\n").encode("utf-8"),
    )
    blobs = _decode_cat_file_batch(data)
    return {
        spec: blobs[object_id]
        for spec, object_id in sha_by_spec.items()
        if object_id in blobs
    }


def _decode_cat_file_batch(data: bytes) -> dict[str, bytes]:
    """Decodifica la respuesta binaria de `cat-file --batch`.

    Before: ``data`` es la respuesta completa de una sesion batch de Git.
    During: consume cada cabecera, payload y separador newline respetando el
        tamano declarado por Git.
    After: devuelve solo los payloads cuyo tipo es ``blob``; un protocolo
        truncado o invalido produce ``MeasurementError``.
    """
    blobs: dict[str, bytes] = {}
    pos = 0
    while pos < len(data):
        end = data.find(b"\n", pos)
        if end < 0:
            raise MeasurementError("cat-file --batch devolvio una cabecera truncada")
        header = data[pos:end].split()
        if len(header) == 2 and header[1] == b"missing":
            pos = end + 1
            continue
        if len(header) != 3:
            raise MeasurementError("cat-file --batch devolvio una cabecera invalida")
        try:
            size = int(header[2])
        except ValueError as exc:
            raise MeasurementError(
                "cat-file --batch devolvio un tamano invalido"
            ) from exc
        start = end + 1
        payload_end = start + size
        if payload_end >= len(data) or data[payload_end : payload_end + 1] != b"\n":
            raise MeasurementError("cat-file --batch devolvio un blob truncado")
        if header[1] == b"blob":
            blobs[header[0].decode("ascii")] = data[start:payload_end]
        pos = payload_end + 1
    return blobs


def _own_branch_refs(repo: Path) -> set[str]:
    """Refs de la rama PROPIA: la local, su upstream y su espejo en cada remoto.

    Una rama propia amendada y re-publicada deja en `origin/<rama>` la fila
    VIEJA de la misma alta: no es una colision con "otra" rama.
    """
    args = ["symbolic-ref", "-q", "--short", "HEAD"]
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitTimeoutError(
            f"git {' '.join(args)} excedio el timeout de "
            f"{GIT_COMMAND_TIMEOUT_SECONDS:g}s"
        ) from exc
    branch = proc.stdout.strip()
    if proc.returncode != 0 or not branch:
        return set()
    own = {f"refs/heads/{branch}"}
    try:
        upstream = git(
            repo, "for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}"
        ).strip()
    except MeasurementError:
        upstream = ""
    if upstream:
        own.add(upstream)
    return own | {
        ref for ref in _all_refnames(repo) if _is_remote_mirror_of(ref, branch)
    }


def _all_refnames(repo: Path) -> list[str]:
    out = git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes")
    return [ln for ln in out.splitlines() if ln.strip()]


def _is_remote_mirror_of(ref: str, branch: str) -> bool:
    """`refs/remotes/<remoto>/<branch>` (el remoto no lleva barras)."""
    parts = ref.split("/", 3)
    return len(parts) == 4 and parts[1] == "remotes" and parts[3] == branch


REF_RESOLUTION_HINT = (
    "Salida: este veredicto NO tiene override (--recibo-file y "
    "--grandfather-cutoff-sha no lo relajan, por diseno). Si es una colision "
    "real, cede la alta MAS RECIENTE: renumera tu alta a un id libre y "
    "regenera su recibo. Si es la MISMA alta (rebasada o cherry-pick y con la "
    "fila editada alli), alinea la fila con la de esa ref o integra esa rama "
    "(merge) para que el id quede en su ancestro comun."
)


class _RefIndex:
    """Unicidad del id de alta entre las refs locales y remotas del repo.

    Before: `repo` es el repo del alta; sin red (las refs remotas pueden estar
        caducas: se declara en el informe).
    During: construccion PEREZOSA (0 altas -> 0 git). Un `for-each-ref`, un
        `cat-file --batch-check` por (tip, superficie), y UN `cat-file --batch`
        que lee TODOS los blobs unicos (deduplicados por sha) de esas
        superficies; el filtro por los ids buscados se aplica DESPUES, sobre
        el contenido ya leido.
    After: `report` anade un veredicto por cada alta cuyo id tiene OTRA fila en
        una ref divergente (sin el id en el ancestro comun). Cualquier fallo
        de medicion se vuelve un AVISO en `warnings` (fail-open): este guard
        nunca bloquea una alta valida por no poder leer refs.

    LIMITE declarado: la rama propia se excluye por NOMBRE de rama (la local,
    su upstream y `refs/remotes/*/<rama>`); una alta propia re-publicada bajo
    otro nombre de rama se ve como ajena. Tampoco ve ramas sin publicar de
    otra maquina u otro clon.
    """

    def __init__(self, repo: Path, surfaces: list[str], head: str) -> None:
        self.repo = repo
        self.surfaces = surfaces
        self.head = head
        self.warnings: list[str] = []
        self.n_refs = 0
        self.n_tips = 0
        self.n_blobs_read = 0
        self.n_unreadable = 0
        self.n_pares_con_fila = 0
        self.n_filas_leidas = 0
        self.n_colisiones = 0
        self.touched = False
        self._tips: dict[str, list[str]] = {}
        self._tip_blobs: dict[str, list[str]] = {}
        self._ids_at: dict[str, set[str]] = {}
        self._merge_bases: dict[tuple[str, str], str] = {}
        self._altas: list[tuple[str, str, dict[str, str]]] = []
        self._rows: dict[str, dict[str, set[str]]] | None = None

    def _load(self) -> None:
        try:
            head_sha = git(self.repo, "rev-parse", self.head or "HEAD").strip()
            own = _own_branch_refs(self.repo)
            out = git(
                self.repo,
                "for-each-ref",
                "--format=%(refname) %(objectname) %(symref)",
                "refs/heads",
                "refs/remotes",
            )
            for line in out.splitlines():
                parts = line.split(" ")
                if len(parts) < 2 or (len(parts) > 2 and parts[2]):
                    continue
                if parts[0] in own or parts[1] == head_sha:
                    continue
                self.n_refs += 1
                self._tips.setdefault(parts[1], []).append(parts[0])
            self.n_tips = len(self._tips)
            self._tip_blobs = self._blobs_per_tip()
        except GitTimeoutError:
            raise
        except (MeasurementError, OSError) as exc:
            self._tips, self._tip_blobs = {}, {}
            self.warnings.append(
                f"unicidad del id entre refs NO verificada ({exc}); "
                "alta no bloqueada por esto"
            )

    def _blobs_per_tip(self) -> dict[str, list[str]]:
        tips = list(self._tips)
        specs = [f"{tip}:{path}" for tip in tips for path in self.surfaces]
        if not specs:
            return {}
        raw = _git_batch(
            self.repo,
            ["cat-file", "--batch-check"],
            ("\n".join(specs) + "\n").encode("utf-8"),
        ).decode("utf-8", "replace")
        answers = raw.splitlines()
        if len(answers) != len(specs):
            raise MeasurementError("cat-file --batch-check devolvio filas de menos")
        per_tip: dict[str, list[str]] = {tip: [] for tip in tips}
        for spec, answer in zip(specs, answers, strict=True):
            fields = answer.split()
            if len(fields) == 3 and fields[1] == "blob":
                per_tip[spec.split(":", 1)[0]].append(fields[0])
            elif not answer.endswith(" missing"):
                self.n_unreadable += 1
        return per_tip

    def _read_blobs(self, blobs: set[str]) -> dict[str, bytes]:
        if not blobs:
            return {}
        data = _git_batch(
            self.repo,
            ["cat-file", "--batch"],
            ("\n".join(sorted(blobs)) + "\n").encode("utf-8"),
        )
        found: dict[str, bytes] = {}
        pos = 0
        while pos < len(data):
            end = data.index(b"\n", pos)
            header = data[pos:end].split()
            if len(header) != 3 or header[1] != b"blob":
                pos = end + 1
                continue
            size = int(header[2])
            found[header[0].decode("ascii")] = data[end + 1 : end + 1 + size]
            pos = end + 1 + size + 1
        self.n_blobs_read += len(found)
        return found

    def defer(self, sha: str, subject: str, candidates: dict[str, str]) -> None:
        """Registra las altas de un commit; el barrido de refs es UNO, al final.

        `candidates` = {id: sha256 de su fila anadida}. Diferirlo evita releer
        los blobs de todas las refs por cada commit con altas (medido en el
        workspace real: ~3 MB de backlog por tip).
        """
        self.touched = True
        self._altas.append((sha, subject, candidates))

    def report(self, lines: list[str], findings: list[dict]) -> None:
        """Contrasta las altas diferidas con las refs y anade lineas/hallazgos."""
        if not self._altas:
            return
        self._load()
        if not self._tip_blobs:
            return
        try:
            for sha, subject, candidates in self._altas:
                _report_ref_collisions(
                    sha, subject, self._collisions(sha, candidates), lines, findings
                )
        except GitTimeoutError:
            raise
        except (MeasurementError, OSError, ValueError) as exc:
            self.warnings.append(
                f"unicidad del id entre refs NO verificada ({exc}); "
                "alta no bloqueada por esto"
            )

    def _rows_of_blobs(self) -> dict[str, dict[str, set[str]]]:
        """{blob: {id: {sha256 de cada fila con ese id}}} para los ids de TODAS las altas."""
        ids = {cid for _s, _j, cands in self._altas for cid in cands}
        if self._rows is not None:
            return self._rows
        needed = {blob for blobs in self._tip_blobs.values() for blob in blobs}
        contents = self._read_blobs(needed)
        text_pat = re.compile("|".join(re.escape(i) for i in sorted(ids)))
        byte_pat = re.compile(text_pat.pattern.encode("utf-8"))
        rows_of_blob: dict[str, dict[str, set[str]]] = {}
        for blob, content in contents.items():
            rows: dict[str, set[str]] = {}
            if byte_pat.search(content):
                text = norm_newlines(content).decode("utf-8", "replace")
                for line in text.splitlines():
                    if not line.lstrip().startswith("|") or not text_pat.search(line):
                        continue
                    for cid in _id_cells_of_row(line) & ids:
                        rows.setdefault(cid, set()).add(_sha(line.encode("utf-8")))
            rows_of_blob[blob] = rows
        self._rows = rows_of_blob
        return rows_of_blob

    def _collisions(
        self, sha: str, candidates: dict[str, str]
    ) -> dict[str, list[tuple[list[str], str]]]:
        """{id: [(refs, tip)]} de ids con OTRA fila en una ref divergente.

        Todas las filas del id en la ref son la candidata -> misma alta (no
        colision). Alguna fila distinta: solo
        es colision si el id NO existia en el ancestro comun de la alta y de
        esa ref (`_id_en_ancestro_comun`): si ya existia, ambas comparten
        linaje (la ref contiene la alta, o es historia previa) y la fila solo
        evoluciono.
        """
        rows_of_blob = self._rows_of_blobs()
        found: dict[str, list[tuple[list[str], str]]] = {}
        for tip, blobs in self._tip_blobs.items():
            for cid in sorted(candidates):
                hashes: set[str] = set()
                for blob in blobs:
                    hashes |= rows_of_blob.get(blob, {}).get(cid, set())
                if not hashes:
                    continue
                self.n_pares_con_fila += 1
                self.n_filas_leidas += len(hashes)
                # Exime solo si TODAS las filas del id en el tip son la
                # candidata: una fila identica no cubre a otra distinta de la
                # misma ref (p.ej. identica en backlog, distinta en archive).
                if hashes <= {candidates[cid]} or self._id_en_ancestro_comun(
                    sha, tip, cid
                ):
                    continue
                found.setdefault(cid, []).append((sorted(self._tips[tip]), tip))
                self.n_colisiones += 1
        return found

    def _id_en_ancestro_comun(self, sha: str, tip: str, cid: str) -> bool:
        """True si `cid` ya tenia fila en merge-base(sha, tip) (mismo linaje).

        Cubre en una sola regla: la ref que CONTIENE la alta (merge-base = el
        propio alta), la ref que es historia previa del alta, y el ticket que
        solo cambio de estado o de superficie en una de las ramas. Una
        colision real exige que las ramas divergieran ANTES de que alguna
        diera de alta el id. Sin ancestro comun (historias sin relacion) el
        id no pudo preceder a la divergencia: no se exime.
        """
        if (sha, tip) not in self._merge_bases:
            args = ["merge-base", sha, tip]
            try:
                proc = subprocess.run(  # noqa: S603
                    ["git", "-C", str(self.repo), *args],  # noqa: S607
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=GIT_COMMAND_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired as exc:
                raise GitTimeoutError(
                    f"git {' '.join(args)} excedio el timeout de "
                    f"{GIT_COMMAND_TIMEOUT_SECONDS:g}s"
                ) from exc
            self._merge_bases[(sha, tip)] = (
                proc.stdout.strip() if proc.returncode == 0 else ""
            )
        base = self._merge_bases[(sha, tip)]
        if not base:
            return False
        if base not in self._ids_at:
            ids: set[str] = set()
            for surface in self.surfaces:
                content = rev_content(self.repo, base, surface)
                if content is not None:
                    ids |= _row_ids_of_content(content)
            self._ids_at[base] = ids
        return cid in self._ids_at[base]

    def summary_lines(self) -> list[str]:
        """Denominador publicado (DoD 3) y avisos; vacio si no hubo altas."""
        if not self.touched:
            return ["unicidad de id entre refs: no aplica (0 altas)"]
        lines = [
            f"unicidad de id entre refs: refs barridas {self.n_refs} "
            f"(tips distintos {self.n_tips}, blobs leidos {self.n_blobs_read}, "
            f"superficies ilegibles {self.n_unreadable}); pares (tip,id) con "
            f"fila en otras refs {self.n_pares_con_fila} (filas distintas "
            f"leidas {self.n_filas_leidas}); colisiones {self.n_colisiones}; "
            "sin fetch (las refs remotas pueden estar caducas)"
        ]
        if self.n_refs == 0:
            lines.append("AVISO: sin refs hermanas que contrastar")
        lines.extend(f"AVISO: {w}" for w in dict.fromkeys(self.warnings))
        return lines


def _report_ref_collisions(
    sha: str,
    subject: str,
    colisiones: dict[str, list[tuple[list[str], str]]],
    lines: list[str],
    findings: list[dict],
) -> None:
    """Una linea y un hallazgo por id en colision (VER_OTRA_RAMA, falla)."""
    for cid in sorted(colisiones):
        motivos = [
            f"el id {cid} ya tiene OTRA fila en {', '.join(refs)} (tip {tip[:12]}) "
            f"y el id no existia en el ancestro comun con el alta {sha[:12]} "
            "(las ramas divergieron antes de que alguna lo diera de alta)"
            for refs, tip in colisiones[cid]
        ]
        lines.append(
            f"ALTA {cid} en {sha[:12]} '{subject}' -> VEREDICTO: {VER_OTRA_RAMA}"
        )
        lines.extend(f"  - {m}" for m in motivos)
        lines.append(f"  {REF_RESOLUTION_HINT}")
        findings.append(
            {
                "commit": sha[:12],
                "candidato_id": cid,
                "veredicto": VER_OTRA_RAMA,
                "motivos": [*motivos, REF_RESOLUTION_HINT],
            }
        )


def _audit_commit(
    repo: Path,
    sha: str,
    surfaces: list[str],
    recibo_files: dict[str, dict],
    altas_procesadas: list[dict],
    lines: list[str],
    findings: list[dict],
    cutoff_sha: str | None = None,
    ref_index: _RefIndex | None = None,
) -> tuple[int, int, int]:
    """Audita UN commit: (filas_anadidas, ids_extraidos, recibos_de_mensaje).

    Mutar `lines`, `findings` y `altas_procesadas` es intencional: es el informe
    acumulado del rango (patron del modulo).
    """
    added, _removed = _added_rows_of_commit(repo, sha, surfaces)
    added_ids: set[str] = set()
    for row in added:
        added_ids |= row_line_ids(row)
    pids = _parent_row_ids(repo, sha, surfaces)
    nuevos = added_ids - pids
    subject = git(repo, "log", "-1", "--format=%s", sha).strip()
    msg_recibos = parse_recibos_from_message(git(repo, "log", "-1", "--format=%B", sha))
    n_recibos_msg = sum(1 for parsed, _raw in msg_recibos if isinstance(parsed, dict))
    findings.extend(_broken_recibo_findings(sha, msg_recibos))
    touched = _touched_paths(repo, sha)
    for raw_id in sorted(nuevos):
        if id_de_mas_de_una_letra(raw_id):
            motivo = _ticket_numbering_message(raw_id)
            lines.append(
                f"ALTA {raw_id} en {sha[:12]} '{subject}' -> VEREDICTO: {motivo}"
            )
            findings.append(
                {
                    "commit": sha[:12],
                    "candidato_id": raw_id,
                    "veredicto": VER_ID_DE_MAS_DE_UNA_LETRA,
                    "motivos": [motivo],
                }
            )
            continue
        recibo = _recibo_de_candidato(raw_id, recibo_files, msg_recibos)
        if recibo is None:
            grandfathered = cutoff_sha is not None and _is_ancestor(
                repo, sha, cutoff_sha
            )
            _registrar_sin_recibo(
                lines,
                findings,
                altas_procesadas,
                sha,
                raw_id,
                subject,
                touched,
                grandfathered=grandfathered,
                causa=_causa_sin_recibo(msg_recibos),
            )
            continue
        extra_lines, finding, registro = _veredicto_con_recibo(
            repo, sha, raw_id, added, subject, recibo, altas_procesadas
        )
        lines.extend(extra_lines)
        findings.append(finding)
        registro["touched"] = touched
        altas_procesadas.append(registro)
    findings.extend(
        _recibos_huerfanos(sha, subject, msg_recibos, nuevos, pids, findings)
    )
    if ref_index is not None and nuevos:
        candidates = {
            raw_id: _sha(
                next(r for r in added if raw_id in row_line_ids(r))
                .rstrip("\r\n")
                .encode("utf-8")
            )
            for raw_id in nuevos
        }
        ref_index.defer(sha, subject, candidates)
    return len(added), len(added_ids), n_recibos_msg


def _contract_blob_at_revision(repo: Path, revision: str, relpath: str) -> bytes | None:
    """Read one contract surface from a revision without consulting the worktree.

    Before: ``repo`` is a git repository and ``revision`` resolves to a commit;
        ``relpath`` is one of the two live-queue surfaces.
    During: checks the tree entry and then reads its blob with ``git show``;
        an absent entry is represented as ``None``.
    After: returns the exact committed bytes or ``None`` when the surface did
        not exist in that revision; git failures for the revision propagate.
    """
    tree = git(repo, "ls-tree", "-r", revision, "--", relpath)
    if not tree.strip():
        return None
    return git_bytes(repo, "show", f"{revision}:{relpath}")


def _contract_violations_at_revision(repo: Path, revision: str) -> list[str]:
    """Run the backlog contract validators against one materialized revision.

    Before: ``revision`` identifies a commit in ``repo`` and the contract
        module is not assumed to have a usable ticket-prefix binding.
    During: resolves and binds the prefix freshly, materializes only the two
        default surfaces from committed blobs, and delegates every rule to
        ``check_backlog_contract``.
    After: returns the validator messages for that revision and clears the
        contract module's process-global binding; an unresolved prefix raises
        ``MeasurementError``.
    """
    unbind_ticket_patterns = None
    try:
        try:
            from scripts.check_backlog_contract import (
                resolve_and_bind,
                unbind_ticket_patterns,
                validate_archive_landing_evidence,
                validate_archive_prose_preservation,
                validate_archive_retired_prose_preservation,
                validate_archive_row_arity,
                validate_archive_states,
                validate_backlog,
                validate_live_archive_integrity,
                validate_live_dependencies,
            )
        except ImportError:  # pragma: no cover - ejecucion directa fuera del motor
            from check_backlog_contract import (  # type: ignore[no-redef]
                resolve_and_bind,
                unbind_ticket_patterns,
                validate_archive_landing_evidence,
                validate_archive_prose_preservation,
                validate_archive_retired_prose_preservation,
                validate_archive_row_arity,
                validate_archive_states,
                validate_backlog,
                validate_live_archive_integrity,
                validate_live_dependencies,
            )

        bound, reason = resolve_and_bind(repo)
        if not bound:
            raise MeasurementError(reason or "ticket_prefix no resoluble")

        with tempfile.TemporaryDirectory(prefix="backlog_contract_") as raw_root:
            root = Path(raw_root)
            for surface in (DEFAULT_BACKLOG, *DEFAULT_ARCHIVES):
                content = _contract_blob_at_revision(repo, revision, surface)
                if content is None:
                    continue
                target = root / surface
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

            violations: list[str] = []
            violations.extend(validate_backlog(root / DEFAULT_BACKLOG))
            for validator in (
                validate_live_archive_integrity,
                validate_archive_row_arity,
                validate_archive_states,
                validate_archive_landing_evidence,
                validate_archive_prose_preservation,
                validate_archive_retired_prose_preservation,
                validate_live_dependencies,
            ):
                violations.extend(validator(root))
            return violations
    except (OSError, RuntimeError, UnicodeError) as exc:
        if isinstance(exc, MeasurementError):
            raise
        raise MeasurementError(f"contrato de cola viva: {exc}") from exc
    finally:
        if unbind_ticket_patterns is not None:
            unbind_ticket_patterns()


def _contract_violation_identity(message: str) -> str:
    """Remove line numbers from one contract diagnostic identity.

    Before: ``message`` is one validator diagnostic that may contain ``at line
        N``.
    During: removes only the numeric line suffix used by location-sensitive
        diagnostics.
    After: returns the stable diagnostic text used as a multiset key.
    """
    return re.sub(r"\bat line \d+\b", "", message)


def _audit_contract_delta(
    repo: Path,
    base: str,
    head: str,
    surfaces: list[str],
    lines: list[str],
    findings: list[dict],
) -> int:
    """Audit newly introduced live-queue contract violations in a range.

    Before: ``base`` and ``head`` delimit a git range, ``surfaces`` are the
        admission surfaces, and ``lines``/``findings`` are the report buffers.
    During: skips non-default surfaces or untouched ranges; otherwise compares
        validator multisets from committed BASE and HEAD, ignoring line numbers.
    After: appends the denominator and each new violation, returns its count,
        and leaves ``findings`` with one JSON item per new occurrence.
    """
    default_surfaces = [DEFAULT_BACKLOG, *DEFAULT_ARCHIVES]
    if surfaces != default_surfaces:
        lines.append(
            "SKIP: contrato de cola viva no aplicado: superficies no son las "
            "superficies por defecto"
        )
        return 0

    touched = git(
        repo, "diff", "--name-only", base, head, "--", *default_surfaces
    ).splitlines()
    if not any(path.strip() for path in touched):
        lines.append(
            "SKIP: contrato de cola viva no calculado: ninguna de las "
            "superficies backlog.md/_archive/backlog_done.md fue tocada"
        )
        return 0

    base_violations = [
        _contract_violation_identity(message)
        for message in _contract_violations_at_revision(repo, base)
    ]
    head_violations = [
        _contract_violation_identity(message)
        for message in _contract_violations_at_revision(repo, head)
    ]
    base_counts = Counter(base_violations)
    head_counts = Counter(head_violations)
    new_counts = head_counts - base_counts
    new_violations = list(new_counts.elements())
    lines.append(
        f"contrato cola viva: BASE={len(base_violations)}; "
        f"HEAD={len(head_violations)}; nuevas={len(new_violations)}"
    )
    for violation in sorted(new_violations):
        lines.append(f"VIOLACION CONTRATO COLA VIVA: {violation}")
        findings.append(
            {
                "veredicto": "CONTRATO_COLA_VIVA_NUEVA",
                "violacion": violation,
            }
        )
    return len(new_violations)


def _exemption_dec(candidate_id: str | None) -> str:
    """DEC que ampara la exencion nombrada de un id.

    Before: ``candidate_id`` es el id de un hallazgo exento (o None).
    During: cada familia de altas cita su DEC autorizadora; el resto conserva la suya.
    After: devuelve el texto de la DEC; no lee ni escribe nada.
    """
    if candidate_id in {
        "WOT-2026-546",
        "WOT-2026-548",
        "WOT-2026-550",
        "WOT-2026-552",
        "WOT-2026-553",
        "WOT-2026-554",
        "WOT-2026-547",
        "WOT-2026-549",
        "WOT-2026-480b",
        "WOT-2026-556",
        "WOT-2026-566",
        "WOT-2026-229j",
        "WOT-2026-087",
        "WOT-2026-229k",
        "WOT-2026-229l",
        "WOT-2026-568",
        "WOT-2026-568b",
        "WOT-2026-569",
    }:
        return "DEC 2794a96d (WOT-2026-576)"
    if candidate_id in {
        "WOT-2026-017d",
        "WOT-2026-109f",
        "WOT-2026-088x",
        "WOT-2026-088y",
    }:
        return "DEC bd521da6 (WOT-2026-262a)"
    if candidate_id in {"WOT-2026-088p", "WOT-2026-141b"}:
        return "DEC 5be64f90 (WOT-2026-231r)"
    if candidate_id == "WOT-2026-127i":
        return "DEC e867021f (WOT-2026-392a)"
    if candidate_id == "WOT-2026-369b":
        return "DEC 9556aa2d (WOT-2026-397a)"
    if candidate_id in {"WOT-2026-146j", "WOT-2026-276d"}:
        return "DEC e3d47c4b (WOT-2026-397b)"
    return "DEC 5ed73b6a (WOT-2026-161c)"


def _apply_admission_6p_exemption(findings: list[dict], lines: list[str]) -> int:
    """Degrada a WARN los hallazgos de la lista cerrada de exencion retroactiva.

    Before: ``findings`` trae hallazgos con ``candidato_id``, ``commit`` (sha12)
        y ``veredicto``; ``lines`` es el informe acumulado.
    During: un hallazgo se degrada SOLO si ``(candidato_id, commit[:12],
        veredicto)`` casa EXACTAMENTE con una tupla de
        ``ADMISSION_6P_RETROACTIVE_EXEMPT``; muta el hallazgo y anade una linea
        visible. Otro commit u otro veredicto del mismo id no se degrada.
    After: devuelve cuantos hallazgos se degradaron; el veredicto nuevo no esta
        en ``FAIL_VERDICTS`` y deja de contar para el fallo global.
    """
    degraded = 0
    for finding in findings:
        original = finding.get("veredicto")
        key = (
            finding.get("candidato_id"),
            str(finding.get("commit", ""))[:12],
            original,
        )
        if key not in ADMISSION_6P_RETROACTIVE_EXEMPT:
            continue
        reason = (
            f"{VER_ADMISSION_WARN_RETROACTIVE}: {original}; exencion retroactiva "
            f"{_exemption_dec(key[0])}"
        )
        finding["veredicto_original"] = original
        finding["veredicto"] = VER_ADMISSION_WARN_RETROACTIVE
        if "clave" in finding:
            finding["clave"] = VER_ADMISSION_WARN_RETROACTIVE
        finding["motivos"] = [*finding.get("motivos", []), reason]
        lines.append(
            f"ALTA {key[0] or '(sin id: recibo ilegible)'} en {key[1]} -> "
            f"VEREDICTO: {reason}"
        )
        degraded += 1
    return degraded


def audit_range(  # noqa: C901
    repo: Path,
    base: str,
    head: str,
    surfaces: list[str],
    extra_recibos: list[dict] | None = None,
    revalidate: dict | None = None,
    cutoff_sha: str | None = None,
    altas_out: list[dict] | None = None,
) -> tuple[int, list[str], list[dict]]:
    """Auditoria del rango (o revalidacion single-recibo si revalidate).

    Devuelve (exit_code, lineas_informe, hallazgos_json). exit 2 = medicion
    fallida; 1 = fallo mecanico; 0 = coherente (incluye 0 altas).
    """
    lines: list[str] = []
    findings: list[dict] = []
    if revalidate is not None:
        return _audit_revalidate(repo, revalidate)

    commits = [
        c
        for c in git(
            repo, "log", "--reverse", "--format=%H", f"{base}..{head}"
        ).splitlines()
        if c.strip()
    ]
    n_added_rows = 0
    n_ids = 0
    n_recibos_msg = 0
    n_recibos_file = len(extra_recibos or [])
    altas_procesadas: list[dict] = []

    recibo_files: dict[str, dict] = {}
    for recibo in extra_recibos or []:
        cid = recibo.get("candidato_id")
        if isinstance(cid, str):
            recibo_files[cid] = recibo

    ref_index = _RefIndex(repo, surfaces, head)
    for sha in commits:
        rows_n, ids_n, recibos_n = _audit_commit(
            repo,
            sha,
            surfaces,
            recibo_files,
            altas_procesadas,
            lines,
            findings,
            cutoff_sha=cutoff_sha,
            ref_index=ref_index,
        )
        n_added_rows += rows_n
        n_ids += ids_n
        n_recibos_msg += recibos_n

    contract_new = _audit_contract_delta(repo, base, head, surfaces, lines, findings)

    lines.insert(
        0, f"rango auditado: {base[:12]}..{head[:12]} ({len(commits)} commit(s))"
    )
    lines.insert(1, f"superficies: {', '.join(surfaces)}")
    lines.insert(
        2,
        f"filas anadidas vistas: {n_added_rows}; ids extraidos: {n_ids}; "
        f"altas detectadas: {len(altas_procesadas)}",
    )
    lines.insert(
        3,
        f"recibos encontrados: {n_recibos_msg} en mensajes de commit "
        f"+ {n_recibos_file} via --recibo-file",
    )
    ref_index.report(lines, findings)
    for offset, summary in enumerate(ref_index.summary_lines()):
        lines.insert(4 + offset, summary)
    if altas_out is not None:
        altas_out.extend(altas_procesadas)
    _apply_admission_6p_exemption(findings, lines)
    fails = [f for f in findings if f.get("veredicto") in FAIL_VERDICTS]
    grandfathered = [
        f for f in findings if f.get("veredicto") == VER_WARN_GRANDFATHERED
    ]
    if fails or contract_new:
        if contract_new and fails:
            verdict = (
                f"VEREDICTO GLOBAL: FALLO ({len(fails)} alta(s) sin recibo "
                f"coherente; {contract_new} violacion(es) nuevas del contrato)"
            )
        elif contract_new:
            verdict = (
                f"VEREDICTO GLOBAL: FALLO ({contract_new} violacion(es) "
                "nuevas del contrato de cola viva)"
            )
        else:
            verdict = (
                f"VEREDICTO GLOBAL: FALLO ({len(fails)} alta(s) sin recibo coherente)"
            )
        lines.append(verdict)
        if grandfathered:
            lines.append(
                f"  grandfathered: {len(grandfathered)} alta(s) pre-cutoff "
                f"(censo 17/30 (57%) sin recibo)"
            )
        return 1, lines, findings
    lines.append(f"VEREDICTO GLOBAL: {VER_COHERENTE}")
    if grandfathered:
        lines.append(
            f"  grandfathered: {len(grandfathered)} alta(s) pre-cutoff "
            f"(censo 17/30 (57%) sin recibo)"
        )
    return 0, lines, findings


def _audit_closeout(
    repo: Path,
    cutoff_sha: str | None = None,
    extra_recibos: list[dict] | None = None,
    motor_dir: Path | None = None,
) -> tuple[int, list[str], bool, list[dict]]:
    """Camino del closeout: rango por defecto + SKIP nombrado si no resuelve.

    Devuelve (exit_code, lineas_informe, skipped_real, hallazgos_json). El
    tercer elemento es un BOOLEANO de skip, nunca la lista de hallazgos: los
    consumidores lo desempaquetan para decidir verde/skip, y confundirlos
    invierte el veredicto (falso verde exactamente cuando hay altas fallidas).

    cutoff_sha=None usa GRANDFATHER_CUTOFF_SHA_DEFAULT (deuda declarada de
    WOT-2026-054m D7): sin este default, el gate bloquea CUALQUIER cierre de
    sesion con las 56 altas historicas de 6d341ff, que nunca pasaron por el
    gate porque este nunca corrio en un cierre real hasta que se detecto
    (2026-09-24). Pasar cutoff_sha="" explicito (string vacio) desactiva el
    grandfather por completo, para quien necesite auditar sin amnistia.

    extra_recibos=None (WOT-2026-089q, hacia adelante -- no retroactivo): antes
    de este cambio, el UNICO llamante real de produccion (`run_backlog_admission_check`
    en `prepush_check.py`) invocaba esta funcion sin forma de inyectar un recibo
    generado FUERA del mensaje del commit, asi que las 2 vias de escape ya
    documentadas en el CLI (`--recibo-file`, `--grandfather-cutoff-sha`) eran
    alcanzables por CLI directo pero COMPLETAMENTE INALCANZABLES desde
    `--session-close` real (medido 2 veces: sesion 2026-09-26 y esta sesion,
    2026-10-02, mismo hallazgo exacto en ambas). Este parametro, retrocompatible
    (default None = comportamiento identico al de antes), permite que un
    llamante que SI tenga recibos externos verificados los inyecte.
    """
    surfaces = [DEFAULT_BACKLOG, *DEFAULT_ARCHIVES]
    if cutoff_sha is None:
        cutoff_sha = GRANDFATHER_CUTOFF_SHA_DEFAULT
    elif cutoff_sha == "":
        cutoff_sha = None
    try:
        base, head = resolve_default_range(repo)
    except GitTimeoutError:
        raise
    except MeasurementError as exc:
        return (
            0,
            [f"SKIP: rango no resoluble ({exc}); el gate no se ha ejecutado"],
            True,
            [],
        )
    if base == head:
        return (
            0,
            [f"0 commits en el rango {base[:12]}..{head[:12]}: 0 altas que contrastar"],
            False,
            [],
        )
    altas: list[dict] = []
    code, lines, findings = audit_range(
        repo,
        base,
        head,
        surfaces,
        extra_recibos=extra_recibos,
        cutoff_sha=cutoff_sha,
        altas_out=altas,
    )
    code, lines, findings = _apply_lens_and_primary_checks(
        repo, head, altas, lines, findings, code, motor_dir
    )
    return code, lines, False, findings


def resolve_default_range(repo: Path) -> tuple[str, str]:
    """Resuelve el rango canonico implicito del gate de admision.

    Before: ``repo`` es un repositorio git con ``origin/main`` y un ``HEAD``
        resolubles.
    During: calcula una sola vez la base ``merge-base(origin/main, HEAD)`` y
        el extremo ``HEAD`` que usan los caminos de rango por defecto.
    After: devuelve ``(base, head)`` como punto unico de verdad; los callers
        con ``--base`` y ``--head`` explicitos siguen pudiendo sobrescribir
        cada extremo de forma independiente.
    """
    return (
        git(repo, "merge-base", "origin/main", "HEAD").strip(),
        git(repo, "rev-parse", "HEAD").strip(),
    )


def _apply_lens_and_primary_checks(
    repo: Path,
    head: str,
    altas: list[dict],
    lines: list[str],
    findings: list[dict],
    code: int,
    motor_dir: Path | None = None,
) -> tuple[int, list[str], list[dict]]:
    """Aplica c-14 y PRIMARY_SOURCE_CHECK a las altas de cualquier rango.

    Before: ``altas`` procede de ``audit_range`` y ``head`` es el extremo
        resuelto del rango que se está auditando.
    During: ejecuta los dos controles y agrega sus hallazgos, mutando el
        veredicto global solo para fallos bloqueantes; ``motor_dir=None`` usa
        el árbol del enlace.
    After: devuelve la misma terna de auditoría con ambos controles aplicados.
    """
    family_findings: list[dict] = []
    for alta in altas:
        commit = alta["commit"]
        ficha_name = f"FICHA_{alta['id']}.md"
        ficha_pairs = _dir_children_at_rev(repo, commit, ".agent/collaboration")
        ficha_texts = {
            Path(path).name: content.decode("utf-8", errors="replace")
            for path, content in ficha_pairs
        }
        family_code, family_lines = check_family_numbering(ficha_texts)
        if family_code:
            motivos = [line for line in family_lines if ficha_name in line]
            if motivos:
                family_findings.append(
                    {
                        "veredicto": VER_FAMILIA_DIVERGENTE,
                        "candidato_id": alta["id"],
                        "commit": commit[:12],
                        "motivos": motivos,
                    }
                )
                lines.extend(
                    f"ALTA {alta['id']} en {commit[:12]} -> {motivo}"
                    for motivo in motivos
                )
    findings.extend(family_findings)
    lens_findings: list[dict] = []
    if not _is_ancestor(repo, LENSES_CUTOFF_SHA, head):
        lines.append("SKIP: corte no resoluble o no ancestro; c-14 no aplicado")
    else:
        lens_findings = [
            _c14_finding(repo, alta, LENSES_CUTOFF_SHA, lines) for alta in altas
        ]
        findings.extend(lens_findings)
    primary_findings: list[dict] = []
    if not _is_ancestor(repo, PRIMARY_SOURCE_CUTOFF_SHA, head):
        lines.append(
            "SKIP: corte no resoluble o no ancestro; PRIMARY_SOURCE_CHECK no aplicado"
        )
    else:
        primary_findings = [
            _primary_source_finding(repo, alta, lines, motor_dir) for alta in altas
        ]
        primary_findings = [finding for finding in primary_findings if finding]
    findings.extend(primary_findings)
    _apply_admission_6p_exemption(lens_findings, lines)
    lens_failures = [
        finding
        for finding in lens_findings
        if finding["veredicto"] == LENTES_TR_NO_CONFORME
    ]
    primary_failures = [
        finding
        for finding in primary_findings
        if finding["veredicto"] == VER_PRIMARY_SOURCE_NO_CONFORME
    ]
    family_failures = [
        finding
        for finding in family_findings
        if finding["veredicto"] == VER_FAMILIA_DIVERGENTE
    ]
    if lens_failures or primary_failures or family_failures:
        failure_count = len(
            {
                finding["candidato_id"]
                for finding in lens_failures + primary_failures + family_failures
            }
        )
        failure_line = (
            f"VEREDICTO GLOBAL: FALLO ({failure_count} alta(s) "
            "no conformes a c-14 o PRIMARY_SOURCE_CHECK)"
        )
        coherent_index = next(
            (
                index
                for index, line in enumerate(lines)
                if line == "VEREDICTO GLOBAL: RECIBO_COHERENTE"
            ),
            None,
        )
        if coherent_index is not None:
            lines[coherent_index] = failure_line
        elif not any("VEREDICTO GLOBAL: FALLO" in line for line in lines):
            lines.append(failure_line)
        code = 1
    return code, lines, findings


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    parser = argparse.ArgumentParser(
        description="Backlog admission guard (WOT-2026-054m): PASO 0 como barrera."
    )
    parser.add_argument(
        "--git-root", type=Path, default=None, help="Repo del backlog (default: cwd)"
    )
    parser.add_argument(
        "--motor-root", default=None, help="Worktree del motor para auditar el rango"
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Base del rango (default: merge-base origin/main HEAD)",
    )
    parser.add_argument(
        "--head", default=None, help="Extremo del rango (default: HEAD)"
    )
    parser.add_argument(
        "--backlog-file",
        default=DEFAULT_BACKLOG,
        help="Superficie viva (relativa al repo)",
    )
    parser.add_argument(
        "--archive-file",
        action="append",
        default=None,
        help="Superficie archive (repetible)",
    )
    parser.add_argument(
        "--recibo-file",
        action="append",
        type=Path,
        default=None,
        help="Recibo JSON externo (repetible; vale con y sin --base/--head)",
    )
    parser.add_argument(
        "--revalidate",
        action="store_true",
        help="Modo consumidor: contrasta contra el corpus ACTUAL",
    )
    parser.add_argument(
        "--recibo",
        type=Path,
        default=None,
        help="Recibo a revalidar (obligatorio con --revalidate)",
    )
    parser.add_argument(
        "--grandfather-cutoff-sha",
        default=None,
        help="SHA de corte grandfather: las altas anteriores a este SHA "
        "se degradan a WARN_GRANDFATHERED (nunca ERROR).",
    )
    parser.add_argument(
        "--check-tr-lenses",
        action="store_true",
        help="comprueba c-14 sobre la ficha de admision de un TR",
    )
    parser.add_argument(
        "--check-ficha",
        type=Path,
        default=None,
        help="comprueba el contrato de la ficha, sin validar lentes",
    )
    parser.add_argument(
        "--for-admission",
        action="store_true",
        help="modo ADMISION: exige autor_modelo fijado y sin placeholder (exclusivo de --check-ficha)",
    )
    parser.add_argument(
        "--check-commit-local",
        action="store_true",
        help="comprueba la admision local del commit staged en backlog.md",
    )
    parser.add_argument(
        "--message-file",
        type=Path,
        default=None,
        help="fichero de mensaje del hook commit-msg (con --check-commit-local)",
    )
    parser.add_argument(
        "--ficha",
        type=Path,
        default=None,
        help="ficha a medir con --check-tr-lenses",
    )
    parser.add_argument("--json", action="store_true", help="Reporte JSON a stdout")
    args = parser.parse_args(argv)

    if args.motor_root is not None and (
        args.revalidate
        or args.check_ficha is not None
        or args.check_tr_lenses
        or args.check_commit_local
    ):
        parser.error(
            "--motor-root solo vale al auditar un rango; no vale con --revalidate, "
            "--check-ficha, --check-tr-lenses ni --check-commit-local"
        )

    if args.for_admission and args.check_ficha is None:
        parser.error("--for-admission exige --check-ficha <ruta>")
    if args.check_tr_lenses:
        return _run_tr_lenses_cli(parser, args.ficha)
    if args.check_ficha is not None:
        return _run_ficha_contract_cli(
            parser,
            args.check_ficha,
            root=args.git_root or Path.cwd(),
            for_admission=args.for_admission,
        )
    if args.check_commit_local:
        if args.message_file is None:
            parser.error("--check-commit-local exige --message-file <path>")
        return check_commit_local(
            (args.git_root or Path.cwd()).resolve(), args.message_file
        )

    repo = (args.git_root or Path.cwd()).resolve()
    surfaces = [args.backlog_file] + (args.archive_file or list(DEFAULT_ARCHIVES))
    try:
        motor_dir = None
        if args.motor_root is not None:
            motor_dir = _validated_motor_root(repo, args.motor_root)
        extra: list[dict] = []
        for path in args.recibo_file or []:
            extra.extend(r for r in _load_recibo_file(path) if isinstance(r, dict))
        if args.revalidate:
            if args.recibo is None:
                parser.error("--revalidate exige --recibo <file>")
            recibo = json.loads(args.recibo.read_text(encoding="utf-8"))
            code, lines, findings = audit_range(
                repo, "", "", surfaces, revalidate=recibo
            )
        elif args.base and args.head:
            altas: list[dict] = []
            code, lines, findings = audit_range(
                repo,
                args.base,
                args.head,
                surfaces,
                extra_recibos=extra,
                cutoff_sha=args.grandfather_cutoff_sha,
                altas_out=altas,
            )
            code, lines, findings = _apply_lens_and_primary_checks(
                repo, args.head, altas, lines, findings, code, motor_dir
            )
        elif args.base or args.head:
            altas = []
            default_base, default_head = resolve_default_range(repo)
            resolved_base = args.base or default_base
            resolved_head = args.head or default_head
            code, lines, findings = audit_range(
                repo,
                resolved_base,
                resolved_head,
                surfaces,
                extra_recibos=extra,
                cutoff_sha=args.grandfather_cutoff_sha,
                altas_out=altas,
            )
            code, lines, findings = _apply_lens_and_primary_checks(
                repo, resolved_head, altas, lines, findings, code, motor_dir
            )
        else:
            # WOT-2026-090s: los recibos de --recibo-file valen tambien sin
            # --base/--head. Esta rama los descartaba en silencio, y es la que
            # usa el hook pre-push del destino.
            code, lines, skipped, findings = _audit_closeout(
                repo,
                cutoff_sha=args.grandfather_cutoff_sha,
                extra_recibos=extra or None,
                motor_dir=motor_dir,
            )
            if skipped:
                print("\n".join(lines))
                return 0
    except MeasurementError as exc:
        print(f"MEDICION_FALLIDA: {exc}")
        return 2
    except (OSError, json.JSONDecodeError) as exc:
        print(f"MEDICION_FALLIDA: {exc}")
        return 2
    if args.json:
        print(
            json.dumps(
                {"exit": code, "lines": lines, "findings": findings},
                ensure_ascii=False,
                indent=1,
            )
        )
    else:
        print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
