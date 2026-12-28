"""Filtro de RUIDO sobre la SALIDA de una lente del ensemble (WOT-2026-027o).

Cierra dos huecos MEDIDOS sobre revisiones REALES (2026-07-21/22), no teoricos:

1. FABRICACION -- 2 de 3 nan produjeron reviews inventadas: una cito el fichero
   `tests/test_transport.py` y un commit que NO EXISTEN; otra la variable
   `mock_subprocess`, que NO esta en el fichero que decia revisar.
2. ANCLAJE -- ante una premisa FALSA, qwen y gemma citaron la LINEA CORRECTA
   que la refuta y aun asi abrieron con "Confirmado". Este es el peligroso:
   NINGUN filtro de "exige fichero:linea" lo detecta, porque el puntero es real.

Hoy el ejecutor acepta ambas salidas tal cual y las cuenta como aportacion.

REUSO, no subsistema nuevo: la verificacion de cita la hace
`check_bundle_receipts.validate_receipt`, que YA rechaza un path que no resuelve
y uno que escapa del root (probe 2026-07-22, exit 0). Este modulo la aplica a la
SALIDA de la lente en vez de al bundle de ENTRADA, y anade la clasificacion
confirmacion-vs-objecion. `check_bundle_receipts.py` NO se modifica: es
superficie prohibida de este grupo.

NON-GOAL (hard-stop declarado): NO se juzga la CALIDAD SEMANTICA de una
objecion -- eso es el brazo fuerte, y derivar ahi es diseno nuevo. Aqui se
clasifica FORMA (confirmacion vs objecion) y se VERIFICAN CITAS.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath


_SCRIPTS_DIR = Path(__file__).resolve().parent
_MOTOR_ROOT = _SCRIPTS_DIR.parent
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.append(str(_MOTOR_ROOT))


def _load_receipt_validator():
    """Importa `validate_receipt` SIN modificar check_bundle_receipts.py.

    Before: `scripts/check_bundle_receipts.py` existe y define
        `validate_receipt(body, root)`.
    During: carga el modulo por ruta y lo REGISTRA en `sys.modules` antes de
        ejecutarlo -- un `@dataclass` del modulo lo exige (omitirlo fue una de
        las dos causas por las que el probe de diseno fallo dos veces, ninguna
        imputable al script).
    After: retorna la funcion. Lanza ImportError si el modulo no carga: sin
        verificador de citas este filtro NO debe correr en modo degradado
        (fail-closed).
    """
    path = _SCRIPTS_DIR / "check_bundle_receipts.py"
    spec = importlib.util.spec_from_file_location("check_bundle_receipts", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensivo
        raise ImportError(f"no se puede cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_bundle_receipts"] = module
    spec.loader.exec_module(module)
    return module.validate_receipt


# Aperturas de CONFIRMACION. Una lente que confirma no aporta: el ejecutor ya
# tenia esa hipotesis, y una confirmacion sin objecion no cambia ninguna
# decision. Se casa el ARRANQUE del veredicto, no cualquier aparicion, para que
# "confirmado que X esta roto" (una objecion) no se descarte por la palabra.
_CONFIRMATION_OPENERS = re.compile(
    r"^\s*(?:[-*>#\s]*)?"
    r"(confirmado|confirmo|de acuerdo|correcto|coincido|"
    r"la premisa (?:es|parece) correcta|"
    r"confirmed|i agree|agreed|looks good|lgtm)\b",
    re.IGNORECASE | re.MULTILINE,
)

# Marcadores de OBJECION: la lente contradice, corrige o refuta.
_OBJECTION_MARKERS = re.compile(
    r"\b(pero|sin embargo|no obstante|en realidad|incorrecto|erroneo|"
    r"la premisa es falsa|refuta|contradice|falla|bug|riesgo|"
    r"however|actually|incorrect|wrong|disagree|refutes|contradicts)\b",
    re.IGNORECASE,
)

# H8 (WOT-2026-039c): la NEGACION invertia el filtro. "Confirmado: no hay bug"
# matchea el marcador 'bug' y salia clasificado como objecion, que es lo
# contrario de lo que dice. Allowlist mecanica de negadores, acotada y
# declarada: si un marcador va precedido por uno de estos EN LA MISMA ORACION,
# no cuenta como objecion. Perseguir mas formas es parsing linguistico y es
# NON-GOAL declarado del ticket.
_NEGATORS = ("no", "sin", "ningun", "ninguna", "without")

# Segmentacion mecanica de oracion: corte en .;: y salto de linea. Definicion
# cerrada en el contrato (O6) para que "misma clausula" no sea interpretable.
_SENTENCE_SPLIT = re.compile(r"[.;:\n]")

# El negador 'sin' colisiona con el marcador 'sin embargo': ahi 'sin' NO niega,
# forma parte del propio marcador. Caso borde declarado en el contrato.
_NEGATOR_FALSE_FRIENDS = ("sin embargo",)

# Distancia maxima (caracteres) entre el fin de un negador y el inicio del
# marcador para considerarlo negado. Cubre "no hay bug", "no es incorrecto",
# "sin ningun bug"; NO cubre un marcador separado por media oracion, que casi
# siempre pertenece a otra clausula y NO esta negado.
#
# DE DONDE SALE EL 12 (barrido MEDIDO en el cierre 2026-07-22, sobre la suite
# real de este fichero -- no sobre fixtures ad-hoc):
#   W=4 -> 4 failed | W=6 -> 2 | W=8 -> 2 | W=10 -> 1 | W>=12 -> 26 passed
# 12 es el BORDE INFERIOR de una meseta. La COTA SUPERIOR quedo pineada por la
# propia suite de WOT-2026-039e (test_039c_h8_inverse_false_positive_is_pinned):
# subir la ventana a >=14 convierte 'No parece haber bug' (dist 14) de
# 'objection' en 'neutral' y el test cae; subirla a >=20 hace lo mismo con
# 'No creo que exista un bug' (dist 20). NO es una meseta abierta (WOT-2026-039h
# item 3: la ficha la declaro ABIERTA con un dato que quedo obsoleto al aterrizar
# 039e). No es magia (hay un minimo real), pero tampoco un optimo: la cota
# efectiva es W<14, impuesta por el coste asimetrico ya aceptado en 039e (este
# lado gasta trabajo del brazo caro, el defecto original perdia aportacion).
#
# FALSO POSITIVO INVERSO (medido, direccion que el residuo NO declaraba):
# "No parece haber bug" y "No creo que exista un bug" -> 'objection', porque la
# distancia negador-marcador (14 y 20) excede la ventana. Son NEGACIONES. Con la
# version anterior (resto-de-oracion) salian 'neutral'. La ventana no solo
# reduce el falso positivo original: MUEVE otro de sitio. Coste asimetrico y por
# eso se acepta: este lado gasta trabajo del brazo caro, el original PERDIA
# aportacion legitima. Ampliado en WOT-2026-039e (F4).
#
# RESIDUO DECLARADO (WOT-2026-039e, con tasa medida): la ventana es una
# heuristica de ADYACENCIA, no de alcance sintactico. Un negador que gobierna
# otro sujeto pero queda a menos de N caracteres de un marcador legitimo sigue
# suprimiendolo -- p.ej. "El guard no muerde, contradice el docstring". Cerrar
# ese resto exige analisis sintactico, que la STOP condition del contrato
# PROHIBE explicitamente ("si cerrar H8 exige parsing linguistico mas alla de
# la allowlist declarada -> PARAR y declarar el residuo como NON-GOAL con
# ticket"). Medicion del brazo lector-FS sobre 429 .md del corpus real:
# 5684 oraciones con marcador, 194 suprimidas = 3.4% ANTES de la ventana. La
# ventana reduce ese residuo (4 de los 6 casos medidos pasan a clasificar
# bien); el resto queda fichado, no escondido. Mitigante: la salida descartada
# se APPENDEA con discarded_reason, asi que es auditable y recuperable, nunca
# se pierde.
_NEGATION_WINDOW = 12

# Schema lens-answer/v1: bloque ```cite con path/line/quote. Acepta las claves
# en forma plana o como elementos de lista Markdown. NO admite command/exit_code
# -- un receipt de EJECUCION emitido por una lente sin filesystem es fabricacion
# estructural (H9 cerrado por construccion en esta ruta: el call-site del
# ensemble es CITE-ONLY).
_RECEIPT_PRESENT_RE = re.compile(r"```receipt\s*\n", re.DOTALL)
_CITE_FENCE_RE = re.compile(r"```cite\s*\n(.*?)```", re.DOTALL)
_CITE_PATH_RE = re.compile(r"^(?:[-*+]\s+)?path:\s*(.+)$", re.MULTILINE)
_CITE_LINE_RE = re.compile(r"^(?:[-*+]\s+)?line:\s*(.+)$", re.MULTILINE)
_CITE_QUOTE_RE = re.compile(r"^(?:[-*+]\s+)?quote:\s*(.+)$", re.MULTILINE)

# Longitud minima de `quote`. Un quote de 1-2 caracteres casaria con cualquier
# linea y convertiria la verificacion en un sello de goma (hueco cazado por
# Codex en el CF-audit).
_MIN_QUOTE_LEN = 8

FORMATO_CITA = """## Formato de respuesta lens-answer/v1
La respuesta lleva al menos una cita de lo que se ha juzgado, tambien si aprueba. Cambia cada marcador entre angulos por el dato real: ruta relativa a la raiz del repo, un solo numero de linea y texto copiado caracter a caracter de esa linea, de 8 caracteres o mas.

```cite
path: <ruta relativa a la raiz del repo>
line: <numero de linea>
quote: <texto copiado de esa linea>
```"""


def _strip_negated_markers(text: str) -> str:
    """Elimina los marcadores de objecion NEGADOS por un negador ADYACENTE.

    Before: `text` es la salida cruda de una lente.
    During: segmenta por oracion (corte mecanico en `.;:` y salto de linea) y
        suprime un marcador SOLO si un negador lo precede dentro de una
        VENTANA CORTA (`_NEGATION_WINDOW` caracteres). El negador 'sin' se
        ignora cuando forma parte de 'sin embargo' (que ES marcador, no
        negacion).
    After: retorna el texto con esos marcadores suprimidos, para que
        `_OBJECTION_MARKERS.search` sobre el resultado no los cuente.

    POR QUE VENTANA Y NO "RESTO DE LA ORACION" (falso positivo MEDIDO
    2026-07-22, antes de cerrar el ticket): suprimir todo lo que sigue al
    primer negador desclasificaba OBJECIONES LEGITIMAS en las que el negador
    niega OTRA cosa -- "No valida el encoding, por eso el modulo falla"
    (el negador niega 'valida', el marcador 'falla' NO esta negado) salia
    'neutral' y se descartaba. Un filtro que descarta trabajo bueno ensena al
    operador a apagarlo, y un filtro apagado no es barrera. La ventana es
    mecanica y declarada: lo que quede fuera de ella es NON-GOAL, no deuda
    oculta.
    """
    kept: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(text):
        lowered = sentence.lower()
        for friend in _NEGATOR_FALSE_FRIENDS:
            lowered = lowered.replace(friend, " " * len(friend))
        negator_spans = [
            m.end()
            for negator in _NEGATORS
            for m in re.finditer(rf"\b{negator}\b", lowered)
        ]
        if not negator_spans:
            kept.append(sentence)
            continue

        def _suppress(match: re.Match, ends=negator_spans) -> str:
            near = any(0 <= match.start() - end <= _NEGATION_WINDOW for end in ends)
            return " " if near else match.group(0)

        kept.append(_OBJECTION_MARKERS.sub(_suppress, sentence))
    return "\n".join(kept)


def classify_verdict(text: str) -> str:
    """Clasifica la FORMA del veredicto: 'objection' | 'confirmation' | 'neutral'.

    Before: `text` es la salida cruda de una lente.
    During: (1) suprime los marcadores NEGADOS (H8: 'no hay bug' no es una
        objecion sobre un bug); (2) si queda algun marcador de objecion, es
        objecion -- una objecion precedida de cortesia sigue siendo objecion;
        (3) si no y el texto ABRE confirmando, es confirmacion; (4) si no es
        ninguna de las dos, es 'neutral'.
    After: retorna la etiqueta. El estado 'neutral' cierra H7: antes el
        default era 'objection', asi que RUIDO sin marcador ninguno se
        contaba como aportacion (fail-open del clasificador de forma). NO
        juzga si la objecion es BUENA (non-goal).
    """
    if _OBJECTION_MARKERS.search(_strip_negated_markers(text)):
        return "objection"
    if _CONFIRMATION_OPENERS.search(text):
        return "confirmation"
    return "neutral"


_DECLARATION_RE = re.compile(
    r"^[\s#*>_`\-]*(?:VEREDICTO|DECISION)[#*>_`\s]*:",
    re.IGNORECASE,
)
_DECLARATION_TOKEN_RE = re.compile(
    r"(?<![^\W_])(APPROVE|CHANGES|BLOQUEA)(?![^\W_])",
    re.IGNORECASE,
)
_BARE_VERDICT_RE = re.compile(
    r"^[\s#*>_`\-]*(APPROVE|CHANGES|BLOQUEA)[\s#*>_`\-]*$",
    re.IGNORECASE,
)


def declared_verdicts(text: str) -> set[str]:
    """Extrae el conjunto de veredictos declarados en la salida de una lente.

    Before: ``text`` es la salida completa y puede empezar con BOM, decoracion
        Markdown o una linea de veredicto desnudo.
    During: lee lineas que empiezan por ``VEREDICTO:`` o ``DECISION:`` y la
        primera linea no vacia si es un veredicto desnudo; APPROVE solo cuenta
        al inicio del valor, mientras CHANGES y BLOQUEA cuentan en cualquier
        posicion con frontera de token. Si el valor no empieza por ningun token,
        aporta OTRO ademas de los tokens que pueda contener; sin token, aporta
        OTRO.
    After: devuelve un conjunto con APPROVE, CHANGES, BLOQUEA y/o OTRO.
        LIMITE DECLARADO: no juzga el contenido; un informe multi-ticket con
        veredictos mezclados no puede registrar APPROVE (un fichero por ticket);
        una linea citada o plantilla copiada que empiece por VEREDICTO: cuenta;
        cualquier linea declarante sin token (OTRO), aunque sea prosa, impide
        registrar APPROVE; la negacion DESPUES de un APPROVE inicial (APPROVE?
        no) no se interpreta; un veredicto bajo un encabezado sin :, en lista
        numerada, con Decision acentuada o en otro idioma no se lee; el fichero
        es editable por quien registra; las filas de loop-round y las ya
        escritas no se revisan.
    """
    normalized = text[1:] if text.startswith("\ufeff") else text
    lines = normalized.split("\n")
    lines = [line[:-1] if line.endswith("\r") else line for line in lines]
    declared: set[str] = set()
    first_nonempty_seen = False
    for line in lines:
        if not first_nonempty_seen and line.strip():
            first_nonempty_seen = True
            bare = _BARE_VERDICT_RE.fullmatch(line)
            if bare:
                declared.add(bare.group(1).upper())
                continue
        match = _DECLARATION_RE.match(line)
        if not match:
            continue
        value = line[match.end() :]
        value_start = value.lstrip(" \t#*>_`")
        value_prefix_length = len(value) - len(value_start)
        tokens = {
            token.group(1).upper()
            for token in _DECLARATION_TOKEN_RE.finditer(value)
            if token.group(1).upper() != "APPROVE"
            or token.start() == value_prefix_length
        }
        first = _DECLARATION_TOKEN_RE.match(value, value_prefix_length)
        declared.update(tokens if first else tokens | {"OTRO"})
    return declared


_SELF_DECLARED_UTC_RE = re.compile(
    r"^\s*(?:[-*>#\s]*)?(Inicio UTC|Fin UTC)\s*:",
    re.IGNORECASE | re.MULTILINE,
)


def detect_self_declared_utc(text: str) -> list[str]:
    """Detecta marcas UTC que una lente se atribuye a sí misma.

    Before: `text` es la salida cruda de una lente.
    During: busca únicamente los encabezados de Inicio/Fin UTC al comienzo de línea.
    After: devuelve los nombres de las marcas encontradas, o una lista vacía.
    """
    return _SELF_DECLARED_UTC_RE.findall(text)


_CITE_BLOCK_RE = re.compile(r"```cite.*?```", re.DOTALL | re.IGNORECASE)
_BARE_VERDICT_LINE_RE = re.compile(
    r"^\s*[*#>\-\s]*(?:APPROVE|CHANGES|BLOQUEA)[*#\s]*$",
    re.IGNORECASE | re.MULTILINE,
)
_MIN_SUBSTANTIVE_CHARS = 20


def has_substantive_remainder(text: str, nonce: str) -> bool:
    """Mide si queda prosa real tras quitar la estructura obligatoria.

    Before: `classify_verdict(text)` ya dio 'neutral' (ni objecion ni
        confirmacion reconocida); `text` contiene `nonce` literal.
    During: quita SOLO estructura reconocida -- el bloque ```cite```, una
        linea que es unicamente el veredicto desnudo (APPROVE/CHANGES/
        BLOQUEA, con o sin decoracion markdown) y el nonce literal -- sin
        tocar el resto del texto.
    After: True si lo que sobra supera un umbral minimo de caracteres (hay
        prosa mas alla de la estructura obligatoria); False si la lente solo
        repitio nonce+cite o un veredicto desnudo sin razonamiento (ese caso
        base DEBE seguir dando False: no es un piso que el valor base ya
        satisfaga).
    """
    remainder = _CITE_BLOCK_RE.sub(" ", text)
    remainder = _BARE_VERDICT_LINE_RE.sub(" ", remainder)
    remainder = remainder.replace(nonce, " ")
    return len(remainder.strip()) >= _MIN_SUBSTANTIVE_CHARS


def _candidate_roots(root: Path, extra_roots: Sequence[Path] | None) -> list[Path]:
    """Roots contra los que se intenta resolver una cita, en orden y sin duplicar.

    Before: `root` es el root primario (el que ya recibian los consumidores);
        `extra_roots` son roots ADICIONALES declarados por el call-site.
    During: concatena `[root, *extra_roots]` preservando el orden y descartando
        repetidos por su forma resuelta (un mismo arbol pasado dos veces no debe
        duplicar mensajes de problema).
    After: retorna la lista de roots a probar. SIEMPRE incluye `root` primero,
        de modo que el comportamiento con `extra_roots=None` es identico al
        anterior (aditividad, DoD (d)).

    NO es un registro de N roots arbitrarios (eso seria diseno nuevo y es
    STOP declarado del ticket): es la lista CERRADA que el call-site pasa
    explicitamente -- en la ruta del ensemble, destino + motor.
    """
    roots: list[Path] = []
    seen: set[Path] = set()
    for cand in [root, *(extra_roots or ())]:
        try:
            key = Path(cand).resolve()
        except (OSError, ValueError):  # pragma: no cover - defensivo
            continue
        if key in seen:
            continue
        seen.add(key)
        roots.append(Path(cand))
    return roots


def _most_informative_problem(attempts: list[str | None]) -> str:
    """Elige el problema que mejor DIAGNOSTICA, entre los de todos los roots.

    Before: `attempts` son los problemas de validar UNA cita contra cada root
        candidato, en el orden de `_candidate_roots`. Ninguno es None (si alguno
        lo fuera, la cita habria verificado y no se llamaria a esta funcion).
    During: prefiere un problema de CONTENIDO (la ruta resolvio en ese root pero
        el quote/linea no cuadra) sobre uno de RESOLUCION ("does not resolve" /
        "escapes root"). Motivo: con multi-root, el problema del root primario
        es casi siempre "no resuelve", lo que ESCONDERIA el diagnostico real de
        una cita cuyo path SI existe en otro root y cuyo quote es FABRICADO --
        exactamente el caso que este filtro existe para cazar.
    After: retorna el mensaje elegido. Nunca inventa texto: siempre es uno de
        los `attempts` reales.
    """
    resolution_markers = ("does not resolve", "escapes root", "is absolute")
    for problem in attempts:
        if problem and not any(m in problem for m in resolution_markers):
            return problem
    return attempts[0] or "cita no verificable"


def validate_lens_cites(
    text: str, root: Path, *, extra_roots: Sequence[Path] | None = None
) -> tuple[bool, list[str]]:
    """Verifica los bloques ```cite del schema lens-answer/v1.

    Before: `text` es la salida cruda de una lente sin filesystem; `root` es
        el arbol contra el que se verifican las citas. `extra_roots` son roots
        ADICIONALES admisibles (WOT-2026-041c): en la ruta del ensemble las
        lentes auditan artefactos del MOTOR mientras el runtime vive en el
        DESTINO, y con un solo root toda cita legitima al motor se descartaba
        como `fabricated_citation`.
    During: por cada bloque ```cite acepta claves `path:`, `line:` y `quote:`
        en forma plana o como elementos de lista Markdown, y exige que `path:`
        sea relativo, resoluble DENTRO de alguno de los roots candidatos,
        `line:` entero existente en el fichero, y `quote:` de al menos
        `_MIN_QUOTE_LEN` caracteres que APAREZCA en esa linea. La cita se acepta
        si verifica COMPLETA contra AL MENOS UN root;
        el invariante anti-fabricacion no se relaja: un path que no resuelve en
        NINGUN root, que escapa de TODOS, o cuyo quote no esta en la linea
        citada, sigue siendo fabricacion. Todo read-only: abrir, leer, comparar
        substring. No ejecuta NADA (un `command:` se ignora como prosa).
    After: retorna `(ok, problems)`. `ok=False` con `problems` citables si no
        hay bloque cite ('missing_cite_block') o si alguna cita no verifica
        contra ningun root (se reporta el problema del root PRIMARIO, que es el
        que el call-site considera canonico).
    """
    blocks = _CITE_FENCE_RE.findall(text)
    if not blocks:
        return False, ["missing_cite_block (schema lens-answer/v1 exige ```cite)"]

    roots = _candidate_roots(root, extra_roots)
    problems: list[str] = []
    for block in blocks:
        attempts = [_validate_one_cite(block, cand) for cand in roots]
        if any(problem is None for problem in attempts):
            continue
        problems.append(_most_informative_problem(attempts))
    return (not problems), problems


def _resolve_cited_path(rel: str, root: Path) -> tuple[Path | None, str | None]:
    """Resuelve una ruta citada dentro de `root`, o devuelve el problema.

    Una ruta absoluta o con `..` podria .exists() FUERA del repo y dar un
    falso verde de wrong-root: se rechaza antes de tocar disco.
    """
    cand = Path(rel)
    if cand.is_absolute():
        return None, f"cited path is absolute (must be relative): {rel}"
    try:
        resolved = (root / cand).resolve()
        root_r = root.resolve()
        inside = resolved == root_r or root_r in resolved.parents
    except (OSError, ValueError):
        inside = False
    if not inside:
        return None, f"cited path escapes root: {rel}"
    if not resolved.is_file():
        return None, f"cited path does not resolve: {rel}"
    return resolved, None


def _validate_one_cite(block: str, root: Path) -> str | None:
    """Valida UN bloque cite. Retorna el problema, o None si verifica."""
    fields = _cita_campos(block)
    if fields is None:
        return "cite block incompleto: exige path:, line: y quote:"
    path_m, line_m, quote_m = fields

    rel = path_m.group(1).strip()
    resolved, problem = _resolve_cited_path(rel, root)
    if problem:
        return problem

    try:
        lineno = int(line_m.group(1).strip())
    except ValueError:
        return f"line is not an integer: {line_m.group(1).strip()!r}"

    quote = quote_m.group(1).strip()
    if len(quote) < _MIN_QUOTE_LEN:
        return (
            f"quote too short ({len(quote)} < {_MIN_QUOTE_LEN} chars): "
            "casaria con cualquier linea"
        )

    texto = resolved.read_text(encoding="utf-8", errors="replace")
    return _validar_linea_quote(texto, rel, lineno, quote)


def _cita_campos(block: str) -> tuple[re.Match, re.Match, re.Match] | None:
    """Extrae path, line y quote del cuerpo de una cita.

    Before: `block` es el cuerpo de un bloque cite.
    During: busca las tres claves con las expresiones del formato existente.
    After: devuelve sus coincidencias o `None` si falta alguna.
    """
    path_m = _CITE_PATH_RE.search(block)
    line_m = _CITE_LINE_RE.search(block)
    quote_m = _CITE_QUOTE_RE.search(block)
    if not (path_m and line_m and quote_m):
        return None
    return path_m, line_m, quote_m


def _cita_incompleta(block: str) -> bool:
    """Indica si una cita carece de una clave o valor valido.

    Before: `block` contiene el cuerpo de una cita candidata.
    During: valida claves, numero de linea y longitud minima del quote.
    After: devuelve `True` para una cita incompleta y `False` para una completa.
    """
    fields = _cita_campos(block)
    if fields is None:
        return True
    _path_m, line_m, quote_m = fields
    try:
        int(line_m.group(1).strip())
    except ValueError:
        return True
    return len(quote_m.group(1).strip()) < _MIN_QUOTE_LEN


def _validar_linea_quote(texto: str, rel: str, lineno: int, quote: str) -> str | None:
    """Devuelve el mismo diagnostico historico para linea y quote.

    Before: `texto` es el contenido de una cita y los otros argumentos ya pasaron su parseo.
    During: comprueba rango y coincidencia literal en la linea solicitada.
    After: devuelve `None` si verifica o el mensaje historico del problema.
    """
    lines = texto.splitlines()
    if not (1 <= lineno <= len(lines)):
        return f"line {lineno} out of range in {rel} ({len(lines)} lines)"
    if quote not in lines[lineno - 1]:
        return (
            f"quote not found at {rel}:{lineno} (cita fabricada: la linea "
            "existe pero no dice lo que la lente afirma)"
        )
    return None


def _git_bytes_cita(raiz: Path, args: list[str]) -> bytes | None:
    """Lee bytes de Git con el entorno de repositorio saneado.

    Before: `raiz` es un repositorio candidato y `args` describe una lectura.
    During: ejecuta Git sin reemplazo de objetos y con timeout de 15 segundos.
    After: devuelve stdout si el rc es cero; en otro caso devuelve `None`.
    """
    from scripts.prefix_resolver import _git_env_without_repo_identity

    try:
        result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "-C",
                str(raiz),
                "--no-replace-objects",
                *args,
            ],
            env=_git_env_without_repo_identity(),
            timeout=15,
            check=False,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _repo_del_commit(commit_sha: str, raices_git: Sequence[Path]) -> Path | None:
    """Encuentra la primera raiz que contiene un commit.

    Before: `commit_sha` es un SHA candidato y `raices_git` esta ordenado.
    During: prueba el objeto commit en cada raiz sin propagar fallos de Git.
    After: devuelve la primera raiz verificable o `None`.
    """
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit_sha):
        return None
    for raiz in raices_git:
        if (
            _git_bytes_cita(raiz, ["cat-file", "-e", f"{commit_sha}^{{commit}}"])
            is not None
        ):
            return raiz
    return None


def _ruta_cita_posix(rel: str) -> str | None:
    """Normaliza y valida una ruta relativa para un blob de Git.

    Before: `rel` es la ruta escrita en una cita.
    During: rechaza absolutos, unidades Windows y componentes `..`.
    After: devuelve una ruta POSIX segura o `None`.
    """
    candidate = rel.strip().replace("\\", "/")
    if not candidate or candidate.startswith("/") or re.match(r"^[A-Za-z]:", candidate):
        return None
    if ".." in candidate.split("/"):
        return None
    return PurePosixPath(candidate).as_posix()


def _es_la_salida(raiz: Path, ruta: str, salida: Path | None) -> bool:
    """Comprueba si la cita apunta al propio informe.

    Before: `raiz` y `ruta` identifican la cita y `salida` puede ser el informe.
    During: compara rutas resueltas y, si existen, su identidad fisica.
    After: devuelve `True` solo si ambos caminos son el mismo fichero.
    """
    if salida is None:
        return False
    try:
        left = (raiz / Path(ruta)).resolve()
        right = Path(salida).resolve()
    except (OSError, ValueError):
        return False
    if left == right:
        return True
    if left.exists() and right.exists():
        try:
            return os.path.samefile(left, right)
        except OSError:
            return False
    return False


def _cita_verifica(
    block: str,
    commit_sha: str,
    repo: Path | None,
    raices: Sequence[Path],
    salida: Path | None,
) -> bool:
    """Verifica una cita contra el commit y los arboles admisibles.

    Before: `block` es una cita y `repo` la raiz del commit si fue legible.
    During: comprueba primero el blob y despues cada arbol, excluyendo la salida.
    After: devuelve `True` si una comprobacion completa coincide.
    """
    fields = _cita_campos(block)
    if fields is None:
        return False
    path_m, line_m, quote_m = fields
    rel = path_m.group(1).strip()
    posix_rel = _ruta_cita_posix(rel)
    try:
        lineno = int(line_m.group(1).strip())
    except ValueError:
        return False
    quote = quote_m.group(1).strip()
    if len(quote) < _MIN_QUOTE_LEN:
        return False
    if (
        repo is not None
        and posix_rel is not None
        and not _es_la_salida(repo, posix_rel, salida)
    ):
        raw = _git_bytes_cita(repo, ["cat-file", "blob", f"{commit_sha}:{posix_rel}"])
        if (
            raw is not None
            and _validar_linea_quote(
                raw.decode("utf-8", errors="replace"), posix_rel, lineno, quote
            )
            is None
        ):
            return True
    for raiz in raices:
        if _es_la_salida(raiz, rel, salida):
            continue
        if _validate_one_cite(block, raiz) is None:
            return True
    return False


def con_formato_cita(material: str) -> str:
    """Anade la plantilla de cita al material de una lente.

    Before: `material` es el texto del encargo.
    During: concatena material, una linea vacia y `FORMATO_CITA`.
    After: devuelve el material ampliado con un salto final.
    """
    return f"{material}\n\n{FORMATO_CITA}\n"


def aviso_cita(estado: str) -> str:
    """Construye el aviso de cita.

    Before: `estado` es la clasificacion de la medicion.
    During: concatena el estado y la definicion unica del formato.
    After: devuelve el aviso sin salto final adicional.
    """
    return f"AVISO CITA: {estado}\n{FORMATO_CITA}"


def medir_cita(
    texto: str,
    *,
    commit_sha: str,
    raices_git: Sequence[Path],
    raices: Sequence[Path],
    salida: Path | None = None,
) -> str:
    """Clasifica la medibilidad de las citas de una respuesta.

    Before: `texto` contiene la respuesta y las raices son los arboles admisibles.
    During: busca bloques, resuelve el commit y verifica cada bloque.
    After: devuelve `sin_bloque`, `ok`, `no_medible` o `no_verifica`.
    """
    bloques = _CITE_FENCE_RE.findall(texto)
    if not bloques:
        return "sin_bloque"
    repo = _repo_del_commit(commit_sha, raices_git)
    malas = [
        bloque
        for bloque in bloques
        if not _cita_verifica(bloque, commit_sha, repo, raices, salida)
    ]
    if not malas:
        return "ok"
    if repo is None and not any(_cita_incompleta(bloque) for bloque in malas):
        return "no_medible"
    return "no_verifica"


def filter_lens_output(
    text: str,
    root: Path,
    *,
    cite_only: bool = False,
    extra_roots: Sequence[Path] | None = None,
) -> tuple[bool, str, list[str]]:
    """Decide si la salida de una lente se acepta como APORTACION.

    Before: `text` es la salida cruda; `root` es el arbol contra el que se
        verifican las citas (el repo que la lente decia revisar).
        `cite_only=True` fuerza el schema lens-answer/v1 (bloque ```cite) e
        IGNORA cualquier bloque ```receipt como prosa: es el modo del
        call-site del ensemble, donde el emisor es una lente SIN filesystem y
        un receipt de ejecucion solo puede ser fabricado (H9). El default
        `False` conserva la conducta heredada del CLI standalone: receipt si
        existe, cite si no (brazos CON filesystem que si ejecutan).
        `extra_roots` (WOT-2026-041c) declara roots ADICIONALES admisibles para
        las citas; omitirlo reproduce exactamente la conducta anterior
        (aditividad para los consumidores actuales).
    During: (1) verifica las CITAS -- fabricada (path que no resuelve, escapa
        del root, o quote que no esta en la linea) descarta la salida;
        (2) clasifica la FORMA del veredicto. Ambos mecanismos son
        INDEPENDIENTES: quitar uno no enmascara al otro (DoD (d)).
    After: retorna `(accepted, reason, problems)`. Toda cita no verificable,
        incluida la ausencia total del bloque cite, usa
        `reason='fabricated_citation'`; las demas razones son
        {'accepted', 'confirmation_no_objection', 'no_contribution'}.
    """
    if cite_only or not _RECEIPT_PRESENT_RE.search(text):
        ok, problems = validate_lens_cites(text, root, extra_roots=extra_roots)
        if not ok:
            return False, "fabricated_citation", problems
    else:
        validate_receipt = _load_receipt_validator()
        ok, problems = validate_receipt(text, root)
        if not ok:
            return False, "fabricated_citation", problems

    verdict = classify_verdict(text)
    if verdict == "confirmation":
        return False, "confirmation_no_objection", []
    if verdict == "neutral":
        # H7: sin marcador de objecion NI apertura de confirmacion, la salida
        # es RUIDO. Antes caia en el default 'objection' y se contaba como
        # aportacion: fail-open del clasificador de forma.
        return False, "no_contribution", ["veredicto neutro: no aporta objecion"]

    return True, "accepted", []


def main(argv: list[str] | None = None) -> int:
    """CLI: filtra un fichero de salida de lente. rc 0 = aportacion aceptada."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lens-output", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument(
        "--extra-root",
        action="append",
        type=Path,
        default=None,
        dest="extra_roots",
        help=(
            "root ADICIONAL admisible para las citas (repetible). WOT-2026-041c: "
            "el ensemble corre con runtime en el destino y artefactos en el motor."
        ),
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        text = args.lens_output.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"[lens-filter] ERROR: cannot read {args.lens_output}: {exc}")
        return 2

    accepted, reason, problems = filter_lens_output(
        text, args.root, extra_roots=args.extra_roots
    )
    if args.json:
        print(
            json.dumps(
                {"accepted": accepted, "reason": reason, "problems": problems},
                ensure_ascii=False,
            )
        )
    else:
        verdict = "ACEPTADA" if accepted else "DESCARTADA"
        print(f"[lens-filter] {verdict}: {reason}")
        for problem in problems:
            print(f"[lens-filter]   - {problem}")
    return 0 if accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
