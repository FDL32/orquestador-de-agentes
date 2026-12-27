#!/usr/bin/env python3
r"""Guard-of-guards: a guard nobody invokes is a norm, not a barrier (WOT-2026-024u).

Un guard esta WIRED sii una superficie que CORRE SOLA alcanza una POSICION DE
EJECUCION cuyo argumento es (transitivamente, con UN salto interprocedural) el
nombre de ese guard. Dos ejes ortogonales; ambos deben ser verdad:

  EJE FRONTERA  -- la superficie corre sola: un hook de pre-commit no-manual, un
    step de workflow bajo push/pull_request sin `if:false`, el `command` de un
    hook de settings.json, y el cuerpo (mas su cierre de imports) de prepush /
    session_closeout / closeout_steps / preflight / el controller. Prompts,
    skills, comentarios, docstrings y TESTS no son superficies: son normas.

  EJE POSICION  -- el nombre esta como argumento de un SINK de lista CERRADA
    (subprocess.*, os.system/exec*, runpy, importlib.import_module,
    spec_from_file_location, exec/eval, un import, o un callable INYECTADO por
    parametro), o fluye a el por UN salto: (a) una variable de fichero asignada
    con el string; (b) un wrapper local (una funcion del mismo fichero que
    contiene un sink es ella misma un sink); (c) el return con nombre resuelto de
    una funcion local. En YAML/JSON, el `entry:` / `run:` / `command` ES la
    posicion (se tokeniza como linea de comando).

Todo lo demas es UNWIRED por defecto (FAIL-CLOSED). Un print, un help=, un
mensaje de error, una clave de dict, un `name:` de hook, una lista de bullets, un
`SKIP_GUARDS`, un `if False:`, un `permissions.deny`, un `stages:[manual]`, un
`workflow_dispatch` -- ninguno alcanza un sink bajo una superficie que corre sola.
Preferimos SIEMPRE un falso-UNWIRED ruidoso (el guard grita "declara esto") a un
falso-WIRED silencioso (que apaga la asimetria sin avisar).

Por que existe (y por que esta es la 4a version)
------------------------------------------------
El 2026-07-14 el mismo fallo salio cinco veces en un dia: el guard existia,
funcionaba, era fail-closed... y nada lo invocaba. v1 bendecia COMENTARIOS de
YAML; v2 filtraba comentarios y conservaba cualquier CONSTANTE STRING (print,
help=); v3 clasificaba por CONTENEDOR (listas, path-chains) -- 54 de 56
construcciones de prosa salian WIRED. Las tres midieron su propiedad con una vara
mas floja que la que predican y salieron verdes: 16 tests, 4 gates y 4094 de
suite pasaron sobre el defecto, porque todos eran hermeticos y el fallo vivia en
la frontera con el repo REAL. Los cazo una auditoria adversarial en contexto
fresco. Un workflow de recon+diseno+ataque (3+3+6 agentes) refuto por ejecucion
la "restriccion dura" que yo daba por cierta: posicion + 1 salto SI decide el
cableado aqui (12/12 cableados reales, 0 regresiones), medido en el repo vivo.

La asimetria -- ahora DOBLE (WOT-2026-024u, hallazgo del des-cableado)
---------------------------------------------------------------------
- Un guard NUEVO sin cablear y sin declarar FALLA. Es lo unico que frena la deuda.
- Un guard que ESTABA cableado por un call-site y deja de estarlo tambien FALLA
  (deteccion de des-cableado). v3 era CIEGO a esto: 3 de los cableados se
  sostenian tambien con prosa viva, asi que borrar su call-site real no los ponia
  unwired. El baseline por-ARISTA (fichero) lo caza sin falsos rojos por edits.

La ruta PYTHON-SINK decide si un string que llega a `subprocess.run(...)` es un
COMANDO o es PROSA. Ocho intentos, ocho agujeros (2026-07-15); la clase de fallo
es que *tokenizar prosa para adivinar si es un comando no converge*. CERRADO por
**WOT-2026-025c** con la reformulacion que este modulo ahora implementa, sin
re-tokenizar prosa:

  R1. SOLO el argumento que ES el comando cuenta: posicionales + kwargs
      `args`/`cmd`/`command`/`location`/`module`. `env=`/`input=`/`cwd=` no son
      argv y no pueden cablear (7o agujero cara-B).
  R2. Dentro de una LISTA argv, solo se miran elementos si argv[0] EJECUTA
      scripts .py: launcher conocido, variable/expresion (sys.executable) o
      path .py directo. Un argv[0] literal no-launcher (echo, git, cat) no
      ejecuta su argumento: los argv[1:] son ARGS, no comandos (7o y 8o
      agujeros, e `isolated_pathtoken_in_echo` que era un residual).
  R3. NUNCA se re-tokeniza prosa: una frase con espacios no se parte como linea
      de comando (agujeros 4-6).

La ruta CONFIG (pre-commit `entry:`, workflow `run:`, settings `command`) sigue
siendo solida e independiente: se parsea estructuralmente y solo se leen los
campos que ejecutan.

Residual declarado que 025c NO cierra (NON-GOAL): un wrapper-local con sink que
NADIE llama (R_EXEC2, `function_never_called` en el corpus) sigue WIRED por
construccion -- el analisis de alcanzabilidad es otro problema, no un parche del
clasificador.

Lo que el AST no decide se DECLARA, no se adivina
-------------------------------------------------
Makefile / shell / callable a >1 salto / glob-discovery / wiring-via-test:
`wired_via` (ruta:N o ruta:N-M, Ancla: `literal`, y probe), con la misma
asimetria y deteccion de stale que `known_unwired`. Guards reales SIN prefijo
(`pre_handoff_guard`): `extra_guards`.
Cada valor debe citar primero una ruta relativa al motor y despues un ancla
entre comillas invertidas. La cita se comprueba contra el fichero, su rango y
el codigo que contiene; la comprobacion no decide si la linea es una llamada.
Un ancla fuera del rango produce un aviso con la sustitucion lista para copiar.
Las rutas absolutas, con unidad o fuera de la raiz, los ficheros ilegibles y
los anclas ausentes o ambiguos son errores.
Los tres bloques viven en `scripts/guard_wiring_policy.yaml` -- NO en este .py: la
deuda dentro de un fichero de la frontera se auto-DoSea (un paso que la imprima
para reportarla cablearia a los declarados; medido: 2/3).

Cada valor `wired_via` se valida contra el motor. Un ROJO (rc 1) cubre valores
no cadena, cita o ancla ausentes, rutas absolutas/con unidad/fuera de la raiz,
ficheros inexistentes, ilegibles o no UTF-8, errores de analisis, rangos
imposibles, anclas ausentes o solo en comentarios/docstrings, y anclas en mas
de una linea de codigo. Un AVISO (rc 0) indica un ancla unica en codigo fuera
del rango y ofrece la sustitucion. La comprobacion no decide si la linea es una
llamada: solo comprueba que el literal aparece una vez y en codigo.

Antes: se corre desde cualquier sitio; resuelve el motor desde la ruta del fichero.
Despues: exit 0 = cada guard sin cablear es una excepcion declarada y con dueno, y
         cada guard del baseline sigue cableado desde su fichero. exit 1 = un guard
         corre en ningun sitio y no esta declarado, una entrada esta stale, una
         cita ROJA, o un guard se ha des-cableado.

La TERCERA asimetria: la deuda HUERFANA (WOT-2026-026v)
-------------------------------------------------------
Una declaracion `known_unwired` acota la deuda solo mientras su dueno siga VIVO.
Si el ticket se archiva y el guard sigue sin cablear, ya no queda nadie que vaya a
cablearlo: la declaracion dejo de ACOTAR la deuda y paso a ESCONDERLA -- y este
gate salia verde igual (el mismo mal que su propio docstring predica: medir la
propiedad con una vara mas floja que la que exige). El cruce owner-vivo se hace
contra la cola VIVA del repo_destino (`backlog.md`), resuelto por la via canonica
(`--project-root` / `AGENT_PROJECT_ROOT` / `motor_destination_link.json`).

Sin destino resoluble el check SKIPEA EXPLICITAMENTE y lo IMPRIME (no calla): un
guard del motor que reviente en un destino sin backlog seria peor que la deuda que
cierra. En modo normal es WARN nombrado; con `--strict`, falla.

El SKIP tiene que ser ALCANZABLE, no solo estar escrito: el backlog se decodifica
en ESTRICTO y una cola sin un solo ticket tambien SKIPEA. Un backlog ilegible que
se lee "a la fuerza" produce cero owners vivos, y cero owners vivos se parece
exactamente a "todos archivados" -- o sea, a un informe de huerfanos del 100% que
seria falso entero (medido: 6 falsos vs 3 reales).

Y la comprobacion vive CABLEADA en el cierre (`prepush_check`, closeout_mode), no
en el hook de pre-commit: alli no hay destino que consultar y cablear una ruta de
esta maquina romperia la portabilidad. Un SKIP permanente habria dejado esto en
NORMA -- que es justo lo que este modulo existe para no tolerar.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import contextvars
import datetime
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tokenize
from collections.abc import Iterator
from pathlib import Path

import yaml


# WOT-2026-152b-1: the link is read through the BOM-tolerant helper that
# prefix_resolver loads by path. If the ``_read_link`` name cannot be imported
# (absent, renamed or raising on access) the link counts as unreadable
# (fail-closed), never a traceback and never a pass.
try:
    try:
        from scripts.prefix_resolver import _read_link
    except ImportError:
        from prefix_resolver import _read_link  # type: ignore[no-redef]
except Exception as _import_exc:  # fail-closed: nothing may escape
    _READ_LINK_IMPORT_FAILURE = f"import: {_import_exc}"

    def _read_link(link_path: Path) -> tuple[dict | None, str | None]:
        return None, _READ_LINK_IMPORT_FAILURE


MOTOR_ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = MOTOR_ROOT / "scripts" / "guard_wiring_policy.yaml"
BASELINE_PATH = MOTOR_ROOT / "tests" / "fixtures" / "guard_wiring_wired_baseline.yaml"

# WOT-2026-042i: deuda declarada (known_unwired con dueno-ticket, sin
# BY-DESIGN) solo bloquea bajo --strict SI el guard nacio en o antes de esta
# fecha -- la deuda HISTORICA queda grandfathered. Un guard NUEVO que nazca
# DESPUES de esta fecha y llegue sin cablear y sin BY-DESIGN razonado bloquea
# SIEMPRE (sin necesitar --strict): "declarar deuda" deja de ser la norma y
# pasa a ser la excepcion. Fecha fija deliberada (NUNCA `date.today()`
# recalculada en cada corrida -- eso dejaria la barrera inerte para siempre,
# porque ningun guard puede nacer "despues de hoy" el mismo dia que corre).
_WIRING_CUTOFF_DATE = datetime.date(2026, 10, 24)

GUARD_PREFIXES = ("check_", "validate_", "guard_")
GUARD_DIRS = ("scripts", ".agent/hooks", "skills", "tools", "bus", "runtime")

_TICKET = re.compile(r"^WOT-\d{4}-\d{3}[a-z]{0,2}$")
# Gemelo NO anclado de _TICKET: _TICKET valida la FORMA de un owner (string
# completo); este scrapea IDs incrustados en la prosa del backlog. Misma
# gramatica a proposito -- si una diverge, un owner valido dejaria de casar
# con su propia fila viva y se reportaria huerfano en falso.
_TICKET_ANYWHERE = re.compile(r"WOT-\d{4}-\d{3}[a-z]{0,2}(?![a-z0-9])")
_BY_DESIGN = "BY-DESIGN:"

# Separadores de token, FUENTE UNICA. El gate de _sink_arg_tokens y el tokenizador
# _path_tokens_in DEBEN usar el mismo conjunto -- el 6o agujero (2026-07-15) fue que
# discrepaban (\s vs [\s,;]+) y una frase unida por coma pasaba el gate.
_SEP = re.compile(r"[\s,;]")

# Lista CERRADA de sinks de ejecucion. `echo`/`print`/`cat` NO estan: eso es lo que
# mata la prosa-con-un-path. Se comparan por nombre punteado y por forma corta.
_EXEC_SINKS = frozenset(
    {
        "subprocess.run",
        "subprocess.Popen",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "os.system",
        "os.popen",
        "os.execv",
        "os.execvp",
        "os.execve",
        "runpy.run_path",
        "runpy.run_module",
        "importlib.import_module",
        "import_module",
        "__import__",
        # carga dinamica por ruta de fichero -> ejecuta el modulo (construct H):
        "importlib.util.spec_from_file_location",
        "util.spec_from_file_location",
        "spec_from_file_location",
        "exec",
        "eval",
        # formas cortas (from subprocess import run):
        "run",
        "Popen",
        "call",
        "check_call",
        "check_output",
        "system",
    }
)

_LAUNCHERS = {
    "python",
    "python3",
    "python.exe",
    "py",
    "uv",
    "uvx",
    "pipx",
    "poetry",
    "hatch",
    "sh",
    "bash",
    "zsh",
    "pwsh",
    "powershell",
    "cmd",
    "node",
    "npx",
    "pytest",
    "pre-commit",
    "make",
    "just",
    "nox",
    "tox",
}
_C_FLAGS = {"-c", "-lc", "-Command", "-command", "/c"}
_AUTO_TRIGGERS = {
    "push",
    "pull_request",
    "pull_request_target",
    "schedule",
    "merge_group",
    "release",
}


# --------------------------------------------------------------------- policy I/O
def _load_policy(path: Path | None = None) -> dict:
    path = path or POLICY_PATH
    if not path.exists():
        return {
            "known_unwired": {},
            "extra_guards": {},
            "wired_via": {},
            "known_hooks": [],
        }
    data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace")) or {}
    return {
        "known_unwired": data.get("known_unwired") or {},
        "extra_guards": data.get("extra_guards") or {},
        "wired_via": data.get("wired_via") or {},
        # WOT-2026-049g: registro POR CLASE de guards sin prefijo que son
        # barreras reales (pip_audit_project, claude_guard_entry,
        # prepush_check). Es el mecanismo, no un parche por caso: el
        # fail-closed del censo de hooks hace visible al PROXIMO guard sin
        # prefijo al nacer.
        "known_hooks": data.get("known_hooks") or [],
    }


def _load_baseline(path: Path | None = None) -> dict[str, list[str]]:
    path = path or BASELINE_PATH
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace")) or {}
    return data.get("wired_baseline") or {}


def _byte_column(line: str, column: int) -> int:
    """Before: receive a source line and an AST UTF-8 byte column.

    During: convert the byte offset to a Python character offset.
    After: return the character offset, preserving non-ASCII source handling.
    """
    return len(line.encode("utf-8")[:column].decode("utf-8", errors="ignore"))


def _code_lines(path: Path, text: str) -> list[str]:  # noqa: C901
    """Before: receive one decoded source file.

    During: parse Python docstrings and tokenize comments, or filter comment-only
    lines for other file types.
    After: return lines whose remaining text is executable/code text.
    """
    lines = re.split(r"\r\n|\r|\n", text)
    if lines and lines[-1] == "":
        lines.pop()
    if path.suffix.lower() != ".py":
        return ["" if line.lstrip().startswith("#") else line for line in lines]

    tree = ast.parse(text, filename=str(path))
    masked = [list(line) for line in lines]

    def mask_span(
        start_line: int,
        start_col: int,
        end_line: int,
        end_col: int,
        *,
        byte_columns: bool = True,
    ) -> None:
        for line_no in range(start_line, end_line + 1):
            if not 1 <= line_no <= len(masked):
                continue
            line = lines[line_no - 1]
            left = start_col if line_no == start_line else 0
            right = end_col if line_no == end_line else len(line)
            if line_no == start_line and byte_columns:
                left = _byte_column(line, start_col)
            if line_no == end_line and byte_columns:
                right = _byte_column(line, end_col)
            for index in range(max(0, left), min(len(masked[line_no - 1]), right)):
                masked[line_no - 1][index] = "\0"

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and getattr(node, "end_lineno", None) is not None
        ):
            mask_span(
                node.lineno, node.col_offset, node.end_lineno, node.end_col_offset
            )

    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    for token in tokens:
        if token.type == tokenize.COMMENT:
            start_line, start_col = token.start
            end_line, end_col = token.end
            mask_span(
                start_line,
                start_col,
                end_line,
                end_col,
                byte_columns=False,
            )
    return ["".join(line) for line in masked]


def _wired_via_findings(  # noqa: C901
    root: Path, wired_via: dict
) -> tuple[list[str], list[str]]:
    """Before: receive the resolved motor root and policy wired-via mapping.

    During: validate each citation, anchor, source file, range, and code location;
    cache each source read once and collect errors and out-of-range warnings.
    After: return ordered error and warning messages ready for console output.
    """
    errors: list[str] = []
    warnings: list[str] = []
    cache: dict[Path, tuple[str, list[str]] | Exception] = {}
    citation_re = re.compile(
        r"(?P<path>\S+?):(?P<start>\d+)(?!\w)(?:-(?P<end>\d+)(?!\w))?"
    )
    anchor_re = re.compile(r"Ancla:\s*`([^`]*)`")

    def escaped(value: object) -> str:
        return str(value).encode("ascii", errors="backslashreplace").decode("ascii")

    for name, value in wired_via.items():
        label = escaped(name)
        if not isinstance(value, str):
            errors.append(f"{label}: el valor no es una cadena")
            continue
        citation = citation_re.search(value)
        anchor_match = anchor_re.search(value)
        if citation is None:
            errors.append(f"{label}: no tiene cita ruta:N o ruta:N-M")
            continue
        if anchor_match is None or not anchor_match.group(1).strip():
            errors.append(f"{label}: no tiene Ancla: con literal no vacio")
            continue
        relative = citation.group("path")
        start = int(citation.group("start"))
        end = int(citation.group("end") or start)
        if re.match(r"^[A-Za-z]:", relative) or relative.startswith(("/", "\\")):
            errors.append(f"{label}: la ruta es absoluta o lleva unidad")
            continue
        try:
            resolved_root = root.resolve()
            target = (resolved_root / Path(relative.replace("\\", "/"))).resolve()
        except (OSError, ValueError, RuntimeError):
            errors.append(f"{label}: no se puede resolver la ruta")
            continue
        try:
            target.relative_to(resolved_root)
        except ValueError:
            errors.append(f"{label}: la ruta queda fuera de la raiz del motor")
            continue
        if target not in cache:
            try:
                if not target.is_file():
                    raise FileNotFoundError(str(target))
                source = target.read_text(encoding="utf-8-sig")
                cache[target] = (source, _code_lines(target, source))
            except (
                OSError,
                UnicodeError,
                SyntaxError,
                tokenize.TokenError,
                ValueError,
                RecursionError,
                MemoryError,
            ) as exc:
                cache[target] = exc
        cached = cache[target]
        if isinstance(cached, Exception):
            if isinstance(cached, UnicodeError):
                cause = "no es UTF-8"
            elif isinstance(
                cached,
                (
                    SyntaxError,
                    tokenize.TokenError,
                    ValueError,
                    RecursionError,
                    MemoryError,
                ),
            ):
                cause = "no se puede analizar"
            elif isinstance(cached, OSError) and not isinstance(
                cached, FileNotFoundError
            ):
                cause = "no se puede leer"
            else:
                cause = "el fichero no existe o no es un fichero"
            errors.append(f"{label}: {cause} ({escaped(cached)})")
            continue
        source, code_lines = cached
        line_count = len(code_lines)
        if start < 1 or end < start or end > line_count:
            errors.append(
                f"{label}: rango imposible {start}-{end} (lineas: {line_count})"
            )
            continue
        anchor = anchor_match.group(1)
        hits = [index + 1 for index, line in enumerate(code_lines) if anchor in line]
        if not hits:
            errors.append(f"{label}: el ancla no esta en ninguna linea de codigo")
        elif len(hits) > 1:
            joined = ", ".join(str(line) for line in hits)
            errors.append(
                f"{label}: el ancla esta en mas de una linea de codigo ({joined})"
            )
        elif hits[0] < start or hits[0] > end:
            citation_text = (
                f"{relative}:{start}" if start == end else f"{relative}:{start}-{end}"
            )
            warnings.append(
                f"{label}: el ancla esta en la linea {hits[0]}, fuera del rango; "
                f"sustituye {escaped(citation_text)} por {escaped(relative)}:{hits[0]}"
            )
    return errors, warnings


# --------------------------------------------------------------- form of a token
def _guard_stem(basename: str) -> str | None:
    stem = basename[:-3] if basename.endswith(".py") else basename
    return stem if stem.startswith(GUARD_PREFIXES) else None


def _path_tokens_in(s: str) -> list[str]:
    """Basenames of .py path TOKENS in a command line. A bare stem ('check_x') is
    NOT a token -- that keeps a `name=`/`choices=`/Enum value out. Y una FRASE con
    un .py incrustado en markdown/backticks tampoco casa: el token debe ser limpio."""
    out: list[str] = []
    for raw in _SEP.split(s.strip()):  # misma FUENTE que el gate (ver _SEP)
        tok = raw.strip().strip("\"'")
        if tok.lower().endswith(".py") and re.fullmatch(
            r"[A-Za-z0-9_.:/\\~$@{}+-]+", tok
        ):
            out.append(re.split(r"[/\\]", tok)[-1])
    return out


_SINK_ARG_TOKEN_CACHE: contextvars.ContextVar[dict[str, tuple[str, ...]] | None] = (
    contextvars.ContextVar("sink_arg_token_cache", default=None)
)


@contextlib.contextmanager
def _sink_token_cache_scope() -> Iterator[None]:
    """Open a per-execution cache for sink argument tokens.

    Before: the current context may contain a cache owned by an outer execution.
    During: install an empty cache and yield control to the caller.
    After: restore the previous context value, including when the caller fails.
    """
    token = _SINK_ARG_TOKEN_CACHE.set({})
    try:
        yield
    finally:
        _SINK_ARG_TOKEN_CACHE.reset(token)


def _sink_arg_tokens(s: str) -> list[str]:
    """Tokens de guard de un string que llega como ARGUMENTO de un sink (subprocess,
    etc.). Un elemento de argv es UN token de path aislado (`"scripts/check_x.py"`) o
    una linea de comando entera (`"python scripts/check_x.py"`).

    NO una FRASE. Una frase con espacios que MENCIONA un .py (`"recuerda check_x.py a
    mano"`, un mensaje de commit, un log de error) es prosa: llega a un sink real
    (`echo`, `git -m`, `logger`) que NO ejecuta su argumento. v1-v3 murieron por medir
    la propiedad con vara floja; v4 la media bien en la ruta CONFIG (via _command_tokens,
    que exige lanzador en argv[0]) y MAL en la ruta python-sink, donde _path_tokens_in
    extraia el .py de cualquier frase (4o agujero, auditoria hermana 2026-07-15).

    Simetria con el lado config: exigimos que el string sea una linea de comando con
    lanzador reconocido (_command_tokens), O un unico token de path SIN espacios
    (_path_tokens_in sobre un string de un solo token). Una frase no es ninguna cosa.
    Con un guardado abierto, cada texto se calcula una vez.
    """
    cache = _SINK_ARG_TOKEN_CACHE.get()
    if cache is not None and s in cache:
        return list(cache[s])
    result = _command_tokens(s)
    # solo si el string ES un unico token (un elemento de argv), no una frase.
    # 6o agujero (auditoria hermana del fix, 2026-07-15): el gate rechazaba solo por
    # \s, pero _path_tokens_in parte por [\s,;]+ -- una frase unida por COMA o
    # PUNTO-Y-COMA ("revisa,check_x.py,manual") no tiene espacios, pasaba el gate, y el
    # .py se extraia igual (cablaba una lista entera de guards de golpe). El gate DEBE
    # usar los MISMOS separadores que el tokenizador: `_SEP`.
    if not result and s.strip() and not _SEP.search(s.strip()):
        result = _path_tokens_in(s)
    if cache is not None:
        cache[s] = tuple(result)
    return result


def _command_tokens(s: str, depth: int = 0) -> list[str]:  # noqa: C901 - parser de linea de comando: flags/-m/-c/prosa-antes-de-path
    """Path-token basenames of a command line whose argv[0] is an allowlisted
    launcher. Recurses into -c/-lc payloads (depth<=2). Empty for a phrase."""
    s = (s or "").strip()
    if not s or depth > 2:
        return []
    try:
        argv = shlex.split(s, posix=True)
    except ValueError:
        argv = s.split()
    while (
        argv and "=" in argv[0] and not argv[0].startswith("-") and "/" not in argv[0]
    ):
        argv = argv[1:]  # VAR=x prefix
    if not argv:
        return []
    exe = re.split(r"[/\\]", argv[0])[-1].lower()
    if exe not in _LAUNCHERS:
        return []
    out: list[str] = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in _C_FLAGS and i + 1 < len(argv):
            out += _payload_tokens(argv[i + 1], exe, depth + 1)
            i += 2
            continue
        if tok == "-m" and i + 1 < len(argv):
            mod = argv[i + 1].split(".")[-1]
            if _guard_stem(mod):
                out.append(mod + ".py")
            i += 2
            continue
        pts = _path_tokens_in(tok)
        if pts and not _prefix_is_command_shaped(argv[1:i]):
            # 5o agujero (2026-07-15): una FRASE cuya 1a palabra coincide con un lanzador
            # ("python revisa scripts/check_x.py luego") pasa el filtro exe y luego
            # _path_tokens_in extrae el .py. Un comando REAL solo tiene flags/opciones/
            # subcomandos entre el lanzador y el script; una frase tiene palabras-prosa.
            # Si hay prosa antes de este .py, no es una linea de comando: descartalo.
            i += 1
            continue
        out += pts
        i += 1
    return out


# Subcomandos de lanzadores que preceden legitimamente a un script (uv run python x.py,
# pre-commit run, poetry run). Lista CERRADA: una palabra fuera de aqui, de los flags y
# de los propios paths, es prosa.
_LAUNCHER_SUBCOMMANDS = {
    "run",
    "exec",
    "tool",
    "python",
    "python3",
    "-m",
    "shell",
    "script",
}


def _prefix_is_command_shaped(prefix: list[str]) -> bool:
    """True si todo lo que hay entre el lanzador y un .py es FLAG, opcion o subcomando
    conocido -- no una palabra de prosa. `python revisa check_x.py` tiene "revisa" en
    medio -> prosa -> False. `uv run python check_x.py` -> todo subcomando -> True."""
    for tok in prefix:
        if tok.startswith("-"):
            continue  # flag/opcion
        if tok.lower() in _LAUNCHER_SUBCOMMANDS:
            continue
        if _path_tokens_in(tok) or "/" in tok or "\\" in tok or "=" in tok:
            continue  # un path o una asignacion VAR=x, no prosa
        return False  # una palabra que no es flag/subcomando/path -> prosa
    return True


def _payload_tokens(payload: str, exe: str, depth: int) -> list[str]:
    """A -c payload: python source (parse it) or a shell line (recurse)."""
    if exe.startswith("py"):
        try:
            return [b for b, _ in _python_invocations(payload)]
        except SyntaxError:
            return []
    out: list[str] = []
    for line in re.split(r"[\n;&|]+", payload):
        out += _command_tokens(line, depth)
    return out


# ------------------------------------------------ python: position + 1 hop
def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _strings_in(node: ast.AST) -> list[str]:
    return [
        n.value
        for n in ast.walk(node)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def _is_const_false(node: ast.AST) -> bool:
    """`False`, `0`, `None` como condicion literal de un `if` -> rama muerta."""
    return isinstance(node, ast.Constant) and not node.value


def _prune_dead_branches(tree: ast.AST) -> None:
    """Vacia in-place el cuerpo de cada `if <falsy-literal>:` (deja el `orelse`).

    No es un evaluador de constantes general (eso seria adivinar): solo el literal
    directo, que es la forma de la familia disabled_code (`if False:`)."""
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for stmt in block:
                if isinstance(stmt, ast.If) and _is_const_false(stmt.test):
                    stmt.body = []  # la rama que nunca corre


def _python_invocations(src: str) -> list[tuple[str, int]]:
    """(basename, lineno) de cada token de path de un guard en POSICION DE
    EJECUCION de `src`, siguiendo las tres aristas de 1 salto. Los imports cuentan
    (importar ejecuta el cuerpo).

    Posicion, nunca contenedor: `["python", "scripts/check_x.py"]` casa porque es
    una lista de comando en un arg de subprocess; `LINES = ["- check_x.py -manual"]`
    no, porque el string es una frase (sin lanzador) y su lista no es arg de sink.
    """
    if _SINK_ARG_TOKEN_CACHE.get() is None:
        with _sink_token_cache_scope():
            return _python_invocations_body(src)
    return _python_invocations_body(src)


def _python_invocations_body(src: str) -> list[tuple[str, int]]:  # noqa: C901 - el nucleo del analisis: 3 aristas de 1 salto + sinks + imports en una pasada
    """Analyze Python source using one local node list per AST scope.

    Before: ``src`` contains Python code whose executable guard references must be found.
    During: prune dead branches, materialize module/function walks, and reuse them.
    After: return ordered evidence; the output order and repetitions are part of the contract.
    """
    tree = ast.parse(src)
    _prune_dead_branches(tree)
    module_nodes = list(ast.walk(tree))
    funcs: dict[str, ast.AST] = {
        n.name: n
        for n in module_nodes
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    function_nodes = {name: list(ast.walk(fn)) for name, fn in funcs.items()}

    def _has_sink(name: str, depth: int = 2) -> bool:
        for n in function_nodes[name]:
            if isinstance(n, ast.Call):
                d = _dotted(n.func)
                if d in _EXEC_SINKS:
                    return True
                if depth and d in funcs and _has_sink(d, depth - 1):
                    return True
        return False

    wrappers = {name for name in funcs if _has_sink(name)}
    sinks = _EXEC_SINKS | wrappers

    env: dict[str, list[str]] = {}
    for n in module_nodes:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name):
                    env.setdefault(t.id, []).extend(_strings_in(n.value))
        elif isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name):
            env.setdefault(n.target.id, []).extend(_strings_in(n.value))

    returns: dict[str, list[str]] = {}
    for name in funcs:
        rs: list[str] = []
        for n in function_nodes[name]:
            if isinstance(n, ast.Return) and n.value is not None:
                rs += _strings_in(n.value)
                for sub in ast.walk(n.value):
                    if isinstance(sub, ast.Name) and sub.id in env:
                        rs += env[sub.id]
        returns[name] = rs
    for n in module_nodes:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name):
                    for sub in ast.walk(n.value):
                        if isinstance(sub, ast.Call) and _dotted(sub.func) in returns:
                            env.setdefault(t.id, []).extend(returns[_dotted(sub.func)])

    out: list[tuple[str, int]] = []

    # imports = ejecucion. Casar el segmento MODULO, no un symbol importado (una
    # colision de nombres bendeciria `from scripts.check_x import main` como `main`).
    for n in module_nodes:
        if isinstance(n, ast.Import):
            for a in n.names:
                for seg in a.name.split("."):
                    if _guard_stem(seg):
                        out.append((seg + ".py", n.lineno))  # noqa: PERF401
        elif isinstance(n, ast.ImportFrom):
            for seg in (n.module or "").split("."):
                if _guard_stem(seg):
                    out.append((seg + ".py", n.lineno))  # noqa: PERF401

    params_of: dict[str, set[str]] = {}
    for name, fn in funcs.items():
        params_of[name] = {a.arg for a in fn.args.args} | {
            a.arg for a in getattr(fn.args, "kwonlyargs", [])
        }

    # WOT-2026-025c: rediseno del clasificador python-sink. Tres reglas cerradas,
    # la reformulacion literal de la ficha (8 agujeros previos, NO parchear mas):
    #
    # 1. SOLO el argumento que ES el comando cuenta. Para subprocess.*/os.*/runpy
    #    es el 1er posicional (o `args=`/`cmd=`/`command=`); para
    #    spec_from_file_location es `location` (2o posicional o kwarg). Los kwargs
    #    que NO son el comando (`env=`, `input=`, `cwd=`, `shell=`, `check=`,
    #    `capture_output=`) NUNCA se miran (7o agujero cara-B: un token en `env=`
    #    no es argv).
    # 2. Dentro de una LISTA argv, los elementos se miran SOLO si argv[0] EJECUTA
    #    scripts .py: un launcher conocido (_LAUNCHERS), una variable/expresion
    #    (sys.executable), o un path .py directo. Un argv[0] literal que NO es
    #    launcher (echo, git, cat, ls...) no ejecuta su argumento: los argv[1:]
    #    son ARGS, no comandos. Esto cierra el 7o agujero (frase con subcomando
    #    tras echo) y el 8o (frase kebab tras echo) SIN re-tokenizar prosa.
    # 3. NUNCA se re-tokeniza prosa: un elemento argv que es una frase con
    #    espacios no se parte como linea de comando (los agujeros 4-6 ya lo
    #    cerraban; aqui se refuerza no mirando argv[1:] de un no-launcher).
    _command_kwargs = {"args", "cmd", "command", "location", "module"}

    def _argv0_executes_scripts(arg: ast.AST) -> bool:
        """True si argv[0] de una lista es un ejecutor de scripts .py."""
        if isinstance(arg, ast.List | ast.Tuple) and arg.elts:
            first = arg.elts[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                exe = re.split(r"[/\\]", first.value)[-1].lower()
                return exe in _LAUNCHERS or first.value.lower().endswith(".py")
            # Name/Attribute/Call (sys.executable, una variable, una expresion)
            # -> ejecutor: el nombre del script va en argv[1:].
            return isinstance(first, ast.Name | ast.Attribute | ast.Call)
        return False

    scopes = [(None, module_nodes)] + [(name, function_nodes[name]) for name in funcs]
    for sname, nodes in scopes:
        params = params_of.get(sname, set())
        for n in nodes:
            if not isinstance(n, ast.Call):
                continue
            d = _dotted(n.func)
            injected = isinstance(n.func, ast.Name) and n.func.id in params
            if d not in sinks and not injected:
                continue
            # WOT-2026-025c regla 1: posicionales + SOLO kwargs-comando. Un kwarg
            # que no es el comando (env=/input=/cwd=/shell=) no puede cablear.
            args = list(n.args) + [
                kw.value for kw in n.keywords if kw.arg in _command_kwargs
            ]
            for arg in args:
                # WOT-2026-025c regla 2: una LISTA argv solo se mira si argv[0]
                # ejecuta scripts .py; si argv[0] es un literal no-launcher (echo,
                # git, cat...), los argv[1:] son argumentos, no comandos.
                if isinstance(
                    arg, ast.List | ast.Tuple
                ) and not _argv0_executes_scripts(arg):
                    continue
                for s in _strings_in(arg):
                    for base in _sink_arg_tokens(s):
                        out.append((base, getattr(arg, "lineno", n.lineno)))  # noqa: PERF401
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Name):
                        for s in env.get(sub.id, []) + returns.get(sub.id, []):
                            for base in _sink_arg_tokens(s):
                                out.append((base, n.lineno))  # noqa: PERF401
                    if isinstance(sub, ast.Call) and _dotted(sub.func) in returns:
                        for s in returns[_dotted(sub.func)]:
                            for base in _sink_arg_tokens(s):
                                out.append((base, n.lineno))  # noqa: PERF401
    return out


# -------------------------------------------------- config: does it run on its own
def _git() -> str:
    return shutil.which("git") or "git"


def _guard_birth_date(path: Path) -> datetime.date | None:
    """Fecha del commit MAS ANTIGUO que anadio `path` (WOT-2026-042i).

    `--follow --diff-filter=A` recorre renames; `git log` lista mas-reciente
    primero, asi que la ultima linea de salida es el alta original. `None`
    si el fichero no esta trackeado, git no esta disponible, o el comando
    falla -- un `None` NUNCA bloquea (ver call-site: se trata como deuda
    grandfathered, fail-open por diseno, igual que el resto de este modulo
    ante ausencia de git).
    """
    try:
        p = subprocess.run(  # noqa: S603
            [
                _git(),
                "-C",
                str(path.parent),
                "log",
                "--follow",
                "--diff-filter=A",
                "--format=%as",
                "--",
                path.name,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0 or not p.stdout.strip():
        return None
    lines = p.stdout.strip().splitlines()
    try:
        return datetime.date.fromisoformat(lines[-1].strip())
    except ValueError:
        return None


def _tracked(root: Path) -> list[str]:
    try:
        p = subprocess.run(  # noqa: S603
            [_git(), "-C", str(root), "ls-files"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.splitlines()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return [
        str(x.relative_to(root)).replace("\\", "/")
        for x in root.rglob("*")
        if x.is_file()
    ]


def _hook_fires(hook: dict, default_stages, files: list[str]) -> bool:
    stages = hook.get("stages") or default_stages or []
    if stages and all(s == "manual" for s in stages):
        return False  # manual-only: es una norma
    if hook.get("always_run"):
        return True
    inc, exc = hook.get("files"), hook.get("exclude")
    cands = files
    if inc:
        cands = [f for f in cands if re.search(inc, f)]
    if exc:
        cands = [f for f in cands if not re.search(exc, f)]
    return bool(cands)  # exclude:'.*' o files:'^$' -> nunca dispara


def _workflow_runs(data: dict) -> bool:
    on = data.get("on")
    if on is None:
        on = data.get(True)  # PyYAML parsea `on:` a secas como True
    if isinstance(on, str):
        on = [on]
    if isinstance(on, dict | list):
        return bool(_AUTO_TRIGGERS & set(on))
    return False


def _step_runs(step: dict) -> bool:
    cond = step.get("if")
    if cond is None:
        return True
    c = str(cond).strip().lower().replace("${{", "").replace("}}", "").strip()
    return c not in {"false", "0", "'false'"}


def _config_commands(root: Path) -> list[tuple[str, str]]:  # noqa: C901 - un parser por formato de config (yaml/json), ramas inherentes
    """Cada comando que un ROOT config entrega a un shell, estructuralmente: (where,
    cmd). Solo campos que EJECUTAN: `entry:` de un hook no-manual, `run:` de un step
    vivo bajo un trigger automatico, `command` de un hook de settings.json
    habilitado. Nunca `name:`, `exclude:`, `permissions.deny`, ni el dict/texto."""
    cmds: list[tuple[str, str]] = []

    pc = root / ".pre-commit-config.yaml"
    if pc.exists():
        data = yaml.safe_load(pc.read_text(encoding="utf-8", errors="replace")) or {}
        files = _tracked(root)
        ds = data.get("default_stages")
        for repo in data.get("repos", []):
            for h in repo.get("hooks", []):
                if _hook_fires(h, ds, files) and h.get("entry"):
                    entry_cmd = " ".join([h["entry"], *(h.get("args") or [])])
                    cmds.append((f"{pc.name}:{h.get('id')}", entry_cmd))

    wdir = root / ".github" / "workflows"
    if wdir.exists():
        for wf in sorted(list(wdir.glob("*.yml")) + list(wdir.glob("*.yaml"))):
            data = (
                yaml.safe_load(wf.read_text(encoding="utf-8", errors="replace")) or {}
            )
            if not _workflow_runs(data):
                continue
            for jname, job in (data.get("jobs") or {}).items():
                if str((job or {}).get("if", "")).strip().lower() in (
                    "false",
                    "${{ false }}",
                ):
                    continue
                for step in (job or {}).get("steps") or []:
                    if not _step_runs(step) or not step.get("run"):
                        continue
                    for line in re.split(r"[\n;]+|&&|\|\|", step["run"]):
                        line = line.split("#", 1)[0].strip()
                        if line:
                            cmds.append((f"{wf.name}:{jname}", line))

    st = root / ".claude" / "settings.json"
    if st.exists():
        try:
            data = json.loads(st.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError:
            data = {}
        for event, groups in (data.get("hooks") or {}).items():
            for g in groups or []:
                for h in g.get("hooks") or []:
                    if h.get("enabled") is False or h.get("type") != "command":
                        continue
                    if h.get("command"):
                        cmds.append((f"settings.json:{event}", h["command"]))
    return cmds


# ---------------------------------------------------------- derived frontier
_DECLARED_ROOTS = (
    "scripts/prepush_check.py",
    "scripts/session_closeout.py",
    ".agent/agent_controller.py",
    # bus/supervisor.py spawns this as a detached subprocess (string path,
    # not an import), so the AST-based import closure never reaches it on
    # its own even though supervisor.py itself is in the closure.
    "scripts/manager_review_bridge.py",
)
_DECLARED_ROOT_GLOBS = ("scripts/preflight_*.py",)


def _settings_py_literals(root: Path) -> list[Path]:
    """Hallazgo #6: los hooks de settings.json son `python -c "<shim>"`. El shim es
    un bootstrap sin prosa cuyo unico fin es localizar+ejecutar UN hook. MAX-RECALL
    acotado: absorbe TODO `.py`-literal del payload a la frontera (la forma
    `next(cands)` esconde el nombre de un sink; aqui la recall es segura porque no
    hay superficie de prosa dentro de un shim de subprocess)."""
    out: list[Path] = []
    st = root / ".claude" / "settings.json"
    if not st.exists():
        return out
    try:
        data = json.loads(st.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError:
        return out
    for groups in (data.get("hooks") or {}).values():
        for g in groups or []:
            for h in g.get("hooks") or []:
                if h.get("enabled") is False:
                    continue
                cmd = h.get("command") or ""
                for m in re.finditer(r"[\w./\\-]+\.py", cmd):
                    base = re.split(r"[/\\]", m.group(0))[-1]
                    for d in (".agent/hooks", "scripts", ".", "tools"):
                        p = root / d / base
                        if p.exists():
                            out.append(p)
    return out


def self_running_paths(root: Path) -> list[Path]:  # noqa: C901 - frontera derivada: semillas + config + cierre de imports
    """La frontera DERIVADA: semillas + lo que ejecutan + su cierre de imports."""
    seen: set[Path] = set()
    order: list[Path] = []

    def add(p: Path):
        p = p.resolve()
        if p.exists() and p not in seen:
            seen.add(p)
            order.append(p)

    for rel in _DECLARED_ROOTS:
        add(root / rel)
    for pat in _DECLARED_ROOT_GLOBS:
        for p in root.glob(pat):
            add(p)
    for _where, raw in _config_commands(root):
        for base in _command_tokens(raw):
            for d in ("scripts", ".agent/hooks", ".", "tools", "skills"):
                add(root / d / base)
    for p in _settings_py_literals(root):
        add(p)

    queue = list(order)
    while queue:
        cur = queue.pop()
        if cur.suffix != ".py":
            continue
        try:
            tree = ast.parse(cur.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, OSError):
            continue
        mods: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods.append(node.module)
        for m in mods:
            cand = root.joinpath(*m.split("."))
            for p in (cand.with_suffix(".py"), cand / "__init__.py"):
                if p.exists() and p.resolve() not in seen:
                    add(p)
                    queue.append(p.resolve())
    return sorted(order)


# -------------------------------------------------------------- the audit
def find_guards(root: Path, extra_guards: dict | None = None) -> dict[str, Path]:
    """Denominador. rglob (no glob plano: v3 era ciego a subdirectorios) + los
    guards sin prefijo DECLARADOS (no hay heuristica fiable de "esto es un guard")."""
    names: dict[str, Path] = {}
    for d in GUARD_DIRS:
        base = root / d
        if not base.exists():
            continue
        for p in base.rglob("*.py"):
            if p.stem.startswith(GUARD_PREFIXES):
                names.setdefault(p.stem, p)
    for stem, rel in (extra_guards or {}).items():
        p = root / rel
        if p.exists():
            names[stem] = p
    return names


def collect_evidence(
    root: Path, extra_guards: dict | None = None
) -> dict[str, list[tuple[str, int]]]:
    """guard -> [(fichero_relativo, linea)] que lo cablean. La ARISTA (que fichero)
    es subproducto: la usa la deteccion de des-cableado."""
    with _sink_token_cache_scope():
        return _collect_evidence_body(root, extra_guards)


def _collect_evidence_body(
    root: Path, extra_guards: dict | None = None
) -> dict[str, list[tuple[str, int]]]:
    """Collect evidence while the caller owns the per-execution token cache.

    Before: ``root`` and optional extra guards identify the evidence frontier.
    During: tokenize configuration and Python invocations in their existing order.
    After: return the complete evidence mapping without retaining execution state.
    """
    ev: dict[str, list[tuple[str, int]]] = {}
    extra_stems = set(extra_guards or {})

    def push(base: str, where: str, line: int):
        stem = base[:-3] if base.endswith(".py") else base
        g = _guard_stem(base) or (stem if stem in extra_stems else None)
        if g:
            ev.setdefault(g, []).append((where, line))

    for where, raw in _config_commands(root):
        for base in _command_tokens(raw):
            push(base, where, 0)

    for p in self_running_paths(root):
        if p.suffix != ".py":
            continue
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
            rel = (
                str(p.relative_to(root)).replace("\\", "/")
                if root in p.parents
                else p.name
            )
            for base, line in _python_invocations(src):
                push(base, rel, line)
        except (SyntaxError, OSError, ValueError):
            continue
    return ev


def audit(
    root: Path,
    policy: dict | None = None,
    *,
    evidence: dict[str, list[tuple[str, int]]] | None = None,
):
    """Devuelve (wired, unwired) -- compat con la firma de v1-v3.

    `evidence` (opcional) reutiliza un dict ya devuelto por `collect_evidence`
    con los MISMOS `root`/`extra_guards` (p.ej. main(), que lo comparte con
    `_dewired`); None (default) recalcula, como siempre."""
    policy = policy or _load_policy()
    guards = find_guards(root, policy["extra_guards"])
    ev = (
        evidence
        if evidence is not None
        else collect_evidence(root, policy["extra_guards"])
    )
    wired, unwired = [], []
    for g in sorted(guards):
        (wired if ev.get(g) else unwired).append(g)
    return wired, unwired


def wiring_edges(
    root: Path,
    policy: dict | None = None,
    *,
    evidence: dict[str, list[tuple[str, int]]] | None = None,
) -> dict[str, set[str]]:
    """guard -> conjunto de FICHEROS que lo cablean. La 'arista' robusta a edits
    inocentes (no fija numeros de linea, solo el fichero+config de origen).

    `evidence` (opcional) reutiliza el dict de `collect_evidence` del llamador
    en vez de recalcular; None (default) mantiene el comportamiento actual."""
    policy = policy or _load_policy()
    ev = (
        evidence
        if evidence is not None
        else collect_evidence(root, policy["extra_guards"])
    )
    return {g: {where.split(":")[0] for where, _ln in sites} for g, sites in ev.items()}


# ---------------------------------------------------------------- format-check
def _bad_owners(known_unwired: dict) -> list[str]:
    return [
        f"{g} -> {owner!r}"
        for g, owner in known_unwired.items()
        if not (_TICKET.match(str(owner)) or str(owner).startswith(_BY_DESIGN))
    ]


def _resolve_destino_root(
    project_root: str | None, workspace_root: str | None
) -> tuple[Path | None, str | None]:
    """Resolve the repo_destino whose backlog says which owners are still alive.

    Before: ``project_root``/``workspace_root`` come from the CLI, both optional
    (the pre-commit call-site passes neither).
    During: precedence (1) ``--project-root`` verbatim; (2) ``AGENT_PROJECT_ROOT``;
    (3) the workspace's ``motor_destination_link.json`` ``destination_root``. The
    link is machine-specific/gitignored, so it is resolved at runtime.
    After: returns ``(Path, None)`` on success, or ``(None, reason)`` so the caller
    SKIPS explicitly. Never raises: a motor guard that crashes in a destination
    without a backlog is worse than the debt it closes.

    Mirror of ``check_backlog_commits_landed._resolve_destino_root``.
    """
    if project_root:
        return Path(project_root).resolve(), None
    env_root = os.environ.get("AGENT_PROJECT_ROOT")
    if env_root:
        return Path(env_root).resolve(), None
    if not workspace_root:
        return None, "no --project-root, no AGENT_PROJECT_ROOT and no --workspace-root"
    link = (
        Path(workspace_root).resolve()
        / ".agent"
        / "config"
        / "motor_destination_link.json"
    )
    data, reason = _read_link(link)
    if data is None:
        if reason == "missing":
            return (
                None,
                f"motor_destination_link.json not found under {workspace_root}",
            )
        return None, f"motor_destination_link.json unreadable: {reason}"
    dest = data.get("destination_root")
    if not dest:
        return None, "motor_destination_link.json has no destination_root"
    return Path(dest).resolve(), None


def _live_owner_tickets(dest_root: Path) -> tuple[set[str] | None, str | None]:
    """Ticket IDs que tienen FILA PROPIA en la cola VIVA del DESTINO.

    Before: ``dest_root`` is a resolved repo_destino whose
    ``.agent/collaboration/backlog.md`` carries the '## Vista rapida' table.
    During: delega en ``check_backlog_debt_ownership._strict_live_ticket_ids``
    (WOT-2026-151a; el extractor se reutiliza, no se escribe un tercero): vivo =
    la celda PROPIA (columna Ticket) de cada fila de 8 celdas de esa tabla. Un ID
    que solo aparece CITADO en la prosa de otra fila (o solo en
    ``_archive/backlog_done.md``) NO cuenta: es justo el dueno archivado que
    buscamos, y raspar menciones lo hacia pasar por vivo (H127; 635 IDs raspados
    frente a 256 filas reales). Import perezoso porque ese modulo importa
    ``_TICKET``/``_BY_DESIGN``/``_resolve_destino_root`` de ESTE: uno de nivel de
    modulo seria circular.
    After: ``(set, None)``, or ``(None, reason)`` when the backlog is absent,
    unreadable, not UTF-8, has no 'Vista rapida' table or no canonical ticket, so
    the caller SKIPS instead of inventing orphans. La lectura es ESTRICTA a
    proposito: con ``errors="replace"`` un backlog no-UTF8 devolvia mojibake, un
    conjunto vacio indistinguible de "todos los owners estan archivados", y el
    cierre acusaba de huerfana a TODA la deuda (medido: 6 huerfanos falsos frente
    a los 3 reales). Esa razon vive ahora en el extractor delegado. Una fila con
    un numero de celdas distinto de 8 (p.ej. un ``|`` dentro de una celda) no
    cuenta como viva: LIMITE conocido, solo WARN.

    Limite (WOT-2026-151a (d), cerrado por WOT-2026-152p): ``audit`` sigue
    descubriendo solo guards del motor, pero el cruce de owners se evalua sobre
    toda la policy ``known_unwired``. Asi una entrada ticket-owned cuyo guard
    vive en el repo_destino (p.ej. ``check_pii_tracked``) tambien se contrasta
    con la cola viva, sin inventar un guard del motor.
    """
    try:
        from scripts.check_backlog_debt_ownership import _strict_live_ticket_ids
    except ImportError:  # pragma: no cover - script ejecutado sin el paquete
        from check_backlog_debt_ownership import (  # type: ignore[no-redef]
            _strict_live_ticket_ids,
        )
    return _strict_live_ticket_ids(dest_root)


def _orphan_owners(
    known_unwired: dict,
    declared: list[str],
    live: set[str],
    stale: set[str] | None = None,
) -> list[str]:
    """Return ticket-owned policy entries whose owners are not live.

    Before: ``known_unwired`` is the complete policy, ``declared`` is the set
    selected for this run, ``live`` contains ticket IDs from the destination's
    canonical live backlog, and ``stale`` contains declarations already found
    wired or absent. ``BY-DESIGN:`` entries are valid non-ticket exceptions.
    During: evaluate every selected policy entry, including guards absent from
    the motor tree, while excluding ``stale`` so its dedicated error is not
    duplicated as an orphan report.
    After: return sorted ``guard -> owner`` lines for ticket owners not in
    ``live``; no filesystem I/O occurs and the invariant is owner liveness,
    never a count (WOT-2026-024t).
    """
    excluded = stale or set()
    return sorted(
        f"{g} -> {known_unwired[g]}"
        for g in declared
        if g not in excluded
        and _TICKET.match(str(known_unwired[g]))
        and str(known_unwired[g]) not in live
    )


def _dewired(
    root: Path,
    policy: dict,
    *,
    evidence: dict[str, list[tuple[str, int]]] | None = None,
) -> list[str]:
    """Guards del baseline que YA NO se cablean desde su fichero declarado. La
    asimetria gemela: un guard que estaba WIRED por un call-site y lo perdio.

    `evidence` (opcional) se reenvia a `wiring_edges`; None (default) recalcula."""
    baseline = _load_baseline()
    if not baseline:
        return []
    edges = wiring_edges(root, policy, evidence=evidence)
    bad: list[str] = []
    for guard, expected_files in baseline.items():
        got = edges.get(guard, set())
        exp = {e.split(":")[0] for e in expected_files}
        if not got or not (got & exp):
            bad.append(
                f"{guard}: esperaba cableado desde {sorted(exp)}, ahora {sorted(got) or 'NADA'}"
            )
    return bad


# ---------------------------------------------------------------------------
# WOT-2026-049g: CENSO DE BARRERAS POR INVOCADORES (denominador por clase).
#
# El censo por GUARD_PREFIXES cierra CASOS, no la CLASE: pip_audit_project,
# claude_guard_entry y prepush_check son barreras vivas invisibles porque su
# nombre no casa el prefijo. Este censo deriva el denominador de los
# INVOCADORES (todo lo que un camino automatico ejecuta ES una barrera, con
# su stage como metadato) y FALLA ante un ejecutable LOCAL de hook no
# reconocido (ni prefijo, ni known_hooks del policy).
#
# RAICES Y PATRONES DEL CENSO (decision de la orquestadora 2026-10-25):
#   - .pre-commit-config.yaml  -> SOLO bloques `repo: local`, parseado como
#     YAML (nunca grep: prepush_check vive hoy en un COMENTARIO de este
#     fichero); stage = stages del hook (default pre-commit).
#   - .claude/settings.json    -> hooks de Claude Code; stage = claude-hook.
#   - .github/workflows/*.yml  -> pasos `run:`; stage = CI.
#   - scripts/closeout_steps/*.py + scripts/session_closeout.py
#                              -> invocaciones de scripts; stage = closeout.
#
# FUERA del denominador POR DISENO: hooks de repos REMOTOS (pre-commit-hooks,
# uv-pre-commit) -- no resuelven a ejecutables de ESTE repo.
# ---------------------------------------------------------------------------

_CENSUS_SCRIPT_RE = re.compile(r"((?:scripts|\.agent[/\\]hooks)(?:[/\\][\w.-]+)+\.py)")
_CLOSEOUT_STEM_RE = re.compile(r"(?:from|import)\s+(?:scripts\.)?([\w_]+)")
# WOT-2026-049g ronda 2: gates.py invoca prepush_check.py por SUBPROCESS
# con nombre literal (no import): censar tambien literales .py que EXISTEN
# en scripts/ (el filtro de existencia evita comentarios y cadenas varias).
_CLOSEOUT_BARE_PY_RE = re.compile(r"([\w_]+\.py)")


def _extract_script_from_entry(entry: str) -> str | None:
    """Path de script de repo (scripts/... o .agent/hooks/...) dentro de entry.

    Before: entry es el comando del hook (str). During: regex sobre la cadena.
    After: la primera ruta encontrada, o None.
    """
    match = _CENSUS_SCRIPT_RE.search(entry or "")
    return match.group(1).replace("\\", "/") if match else None


def _existing_settings_script(root: Path, relative: str) -> str | None:
    """Resolve one settings path only when it is a local existing file.

    Before: ``root`` is the censused tree and ``relative`` is a candidate path.
    During: normalize separators, enforce the two allowed script prefixes, and
        resolve containment below ``root``.
    After: return the normalized relative path for an existing file, otherwise
        ``None`` without raising filesystem errors.
    """
    normalized = relative.replace("\\", "/")
    if not (
        normalized.startswith("scripts/") or normalized.startswith(".agent/hooks/")
    ):
        return None
    candidate = (root / Path(normalized)).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return normalized if candidate.is_file() else None


def _literal_path_parts(node: ast.AST) -> list[str] | None:
    """Read path segments from a Python slash-concatenation expression.

    Before: ``node`` is an AST node from a hook's ``python -c`` command.
    During: recursively accept string constants joined with ``/`` and one
        non-literal base object such as ``r`` or ``Path(...)``.
    After: return ordered path segments or ``None`` for unrelated expressions.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
        return None
    if not isinstance(node.right, ast.Constant) or not isinstance(
        node.right.value, str
    ):
        return None
    left = _literal_path_parts(node.left)
    if left is None and isinstance(
        node.left, (ast.Name, ast.Attribute, ast.Call, ast.Subscript)
    ):
        left = []
    return None if left is None else [*left, node.right.value]


def _settings_script_paths(command: str, root: Path) -> list[str]:
    """Extract existing local script paths from one Claude hook command.

    Before: ``command`` is one JSON hook command and ``root`` is the tree whose
        settings file is being censused.
    During: direct commands use the path regex; ``python -c`` commands are
        parsed as Python and only slash-concatenated path expressions or exact
        path literals are considered. Embedded message text is never searched.
        If the ``-c`` form is not recognized, no path is censused (invisible,
        never falsely censused).
    After: return sorted, normalized relative ``.py`` paths that exist below
        ``root``; malformed commands and outside-root paths return no paths.
    """
    if not isinstance(command, str):
        return []
    found: set[str] = set()
    code_match = re.search(r"(?:^|\s)-c\s+\"(?P<code>.*)\"\s*$", command)
    if not code_match:
        if re.search(r"(?:^|\s)-c(?:\s|$)", command):
            return []
        direct = _extract_script_from_entry(command)
        if direct:
            resolved = _existing_settings_script(root, direct)
            if resolved:
                found.add(resolved)
        return sorted(found)

    try:
        tree = ast.parse(code_match.group("code"))
    except SyntaxError:
        return []
    return _python_settings_script_paths(tree, root)


def _python_settings_script_paths(tree: ast.AST, root: Path) -> list[str]:
    """Extract existing paths from parsed Python hook code.

    Before: ``tree`` is parsed from a hook's ``python -c`` command and ``root``
        is its owning repository.
    During: inspect slash expressions and exact string constants, resolving only
        local files below ``root``.
    After: return sorted unique relative script paths; prose inside a larger
        string cannot become a candidate.
    """
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = _literal_path_parts(node)
            if parts:
                resolved = _existing_settings_script(root, "/".join(parts))
                if resolved:
                    found.add(resolved)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            resolved = _existing_settings_script(root, node.value)
            if resolved:
                found.add(resolved)
    return sorted(found)


def _census_pre_commit(motor_root: Path, found: dict) -> None:
    """Fuente 1: .pre-commit-config.yaml, SOLO bloques repo: local (via YAML)."""
    pc_path = motor_root / ".pre-commit-config.yaml"
    if not pc_path.is_file():
        return
    try:
        data = yaml.safe_load(pc_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, yaml.YAMLError):
        return
    for repo in (data or {}).get("repos") or []:
        if not isinstance(repo, dict) or repo.get("repo") != "local":
            continue
        for hook in repo.get("hooks") or []:
            entry = hook.get("entry") or ""
            if not isinstance(entry, str):
                entry = " ".join(str(x) for x in entry)
            script = _extract_script_from_entry(entry)
            if script:
                stages = hook.get("stages") or ["pre-commit"]
                found.setdefault(script, []).append(
                    {"source": "pre-commit-config.yaml", "stage": ",".join(stages)}
                )


def _census_claude_settings(settings_path: Path, found: dict) -> None:
    """Fuente 2: .claude/settings.json (hooks de Claude Code).

    Los commands construyen la ruta por CONCATENACION con comillas
    (``e=r/'.agent'/'hooks'/'claude_guard_entry.py'``), que el regex de rutas
    no casa: se extraen tokens `*.py` del command y se resuelven contra
    .agent/hooks/ del mismo arbol (WOT-2026-049g ronda 2).
    """
    if not settings_path.is_file():
        return
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return
    for value in (data or {}).get("hooks", {}).values():
        for matcher in value or []:
            for hook in matcher.get("hooks", []):
                command = hook.get("command") or ""
                for script in _settings_script_paths(
                    command, settings_path.parent.parent
                ):
                    found.setdefault(script, []).append(
                        {"source": ".claude/settings.json", "stage": "claude-hook"}
                    )


def _census_workflows(motor_root: Path, found: dict) -> None:
    """Fuente 3: .github/workflows/*.yml y *.yaml (pasos run:)."""
    wf_dir = motor_root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return
    for wf in sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))):
        try:
            data = yaml.safe_load(wf.read_text(encoding="utf-8", errors="replace"))
        except (OSError, yaml.YAMLError):
            continue
        for job in (data or {}).get("jobs", {}).values():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps", []):
                script = _extract_script_from_entry(step.get("run") or "")
                if script:
                    found.setdefault(script, []).append(
                        {"source": f".github/workflows/{wf.name}", "stage": "CI"}
                    )


def _census_closeout(motor_root: Path, found: dict) -> None:
    """Fuente 4: scripts/closeout_steps/*.py + scripts/session_closeout.py."""
    closeout_sources: list[Path] = list(
        (motor_root / "scripts" / "closeout_steps").glob("*.py")
    )
    session_closeout = motor_root / "scripts" / "session_closeout.py"
    if session_closeout.is_file():
        closeout_sources.append(session_closeout)
    for src in closeout_sources:
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Ronda 3 (hallazgo Codex): los literales .py se censan SOLO en lineas
        # de codigo -- una linea de COMENTARIO que menciona foo.py no es una
        # invocacion.
        code_lines = "\n".join(
            line for line in text.splitlines() if not line.strip().startswith("#")
        )
        for match in _CLOSEOUT_STEM_RE.finditer(code_lines):
            stem = match.group(1)
            if stem in ("scripts",):
                continue
            if (motor_root / "scripts" / f"{stem}.py").is_file():
                found.setdefault(f"{stem}.py", []).append(
                    {"source": f"scripts/{src.name}", "stage": "closeout"}
                )
        for match in _CENSUS_SCRIPT_RE.finditer(code_lines):
            found.setdefault(match.group(1), []).append(
                {"source": f"scripts/{src.name}", "stage": "closeout"}
            )
        for match in _CLOSEOUT_BARE_PY_RE.finditer(code_lines):
            candidate = f"scripts/{match.group(1)}"
            if (motor_root / candidate).is_file():
                found.setdefault(candidate, []).append(
                    {"source": f"scripts/{src.name}", "stage": "closeout"}
                )


def census_hooks(motor_root: Path, project_root: Path | None = None) -> dict:
    """Inventario invocador->barrera con stage como metadato (read-only).

    Before: motor_root (config/workflows/closeout); project_root OPCIONAL
        (WOT-2026-049g ronda 2: claude_guard_entry vive SOLO en el
        .claude/settings.json del DESTINO -- sin esto el caso 2 de la ficha
        sigue invisible). During: 4+1 fuentes sin escritura. After:
        {script_rel: [{source, stage}]} ordenado.
    """
    found: dict[str, list[dict[str, str]]] = {}

    def _add(script: str, source: str, stage: str) -> None:
        found.setdefault(script, []).append({"source": source, "stage": stage})

    _census_pre_commit(motor_root, found)
    _census_claude_settings(motor_root / ".claude" / "settings.json", found)
    _census_workflows(motor_root, found)
    _census_closeout(motor_root, found)
    if project_root is not None:
        _census_claude_settings(project_root / ".claude" / "settings.json", found)
    return {k: found[k] for k in sorted(found)}


def _classify_hook_script(
    script: str, known_hooks: list[str]
) -> tuple[str, str | None]:
    """(clasificacion, razon) de un ejecutable del censo de hooks.

    Before: script ruta relativa (scripts/... o .agent/hooks/...); known_hooks
        registro POR CLASE del policy. During: prefijo o registro. After:
        ("reconocido", via) o ("no-reconocido", None).
    """
    basename = Path(script).stem
    for prefix in GUARD_PREFIXES:
        if basename.startswith(prefix):
            return "reconocido", f"prefijo {prefix}"
    if basename in known_hooks:
        return "reconocido", "known_hooks (registro por clase)"
    return "no-reconocido", None


def hook_census_report(
    motor_root: Path,
    policy: dict,
    enforce: bool = False,
    project_root: Path | None = None,
) -> int:
    """Informe del censo de hooks; con enforce, rc 1 si hay no-reconocidos.

    Before: motor_root; policy con known_hooks; project_root opcional (para el
        .claude/settings.json del destino). During: census_hooks +
        clasificacion + impresion por guard (invocadores y stages). After:
        rc 0 (informe, 0 no-reconocidos) o rc 1 (enforce y hay
        no-reconocidos locales). Nunca escribe.
    """
    census = census_hooks(motor_root, project_root)
    known_hooks = policy.get("known_hooks", [])
    unrecognized: list[str] = []
    print(
        f"[hook-census] {len(census)} ejecutable(s) invocado(s) por caminos automaticos:"
    )
    for script, invokers in census.items():
        cls, reason = _classify_hook_script(script, known_hooks)
        stages = ", ".join(sorted({i["stage"] for i in invokers}))
        sources = ", ".join(i["source"] for i in invokers)
        if cls == "no-reconocido":
            unrecognized.append(script)
            print(f"  NO-RECONOCIDO {script} [{stages}] ({sources})")
        else:
            print(f"  ok {script} [{stages}] ({sources}) via {reason}")
    if unrecognized:
        print(
            f"[hook-census] {len(unrecognized)} ejecutable(s) LOCAL(ES) no "
            "reconocido(s): registra en known_hooks (si es barrera real por "
            "clase) o renombra con prefijo. Ejecutable no censado = barrera "
            "invisible para el auditor de barreras."
        )
        if enforce:
            return 1
    else:
        print("[hook-census] 0 no-reconocidos: el denominador cubre la flota.")
    return 0


def main(argv: list[str] | None = None) -> int:  # noqa: C901 - CLI: format-check + des-cableado + declarados + stale
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--motor-root", default=str(MOTOR_ROOT))
    ap.add_argument(
        "--strict",
        action="store_true",
        help="fail on the declared debt too (retro audit; BY-DESIGN never fails)",
    )
    ap.add_argument(
        "--project-root",
        default=None,
        help="repo_destino whose live backlog decides if a debt owner is still alive",
    )
    ap.add_argument(
        "--workspace-root",
        default=None,
        help="workspace holding .agent/config/motor_destination_link.json (fallback)",
    )
    ap.add_argument(
        "--hook-census",
        action="store_true",
        help=(
            "WOT-2026-049g: censo de barreras por INVOCADORES (informe con "
            "stages; sin escritura)."
        ),
    )
    ap.add_argument(
        "--enforce",
        action="store_true",
        help="Con --hook-census: rc 1 si hay ejecutables locales no reconocidos.",
    )
    args = ap.parse_args(argv)
    root = Path(args.motor_root).resolve()
    policy = _load_policy()

    # WOT-2026-049g: modo censo de hooks (informe o enforce).
    if getattr(args, "hook_census", False):
        return hook_census_report(
            root,
            policy,
            enforce=args.enforce,
            project_root=Path(args.project_root) if args.project_root else None,
        )

    known = policy["known_unwired"]
    wired_via = policy["wired_via"]

    citation_errors, citation_warnings = _wired_via_findings(root, wired_via)
    for message in citation_errors:
        print(f"[guard-wiring] ERROR: {message}")
    for message in citation_warnings:
        print(f"[guard-wiring] AVISO: {message}")

    bad = _bad_owners(known)
    if bad:
        print("[guard-wiring] ERROR: allowlist entries with an unusable owner:")
        for b in bad:
            print(f"    {b}")
        print("  An owner must be a ticket (WOT-YYYY-NNNx) or start with 'BY-DESIGN:'.")
        return 1

    ev = collect_evidence(root, policy["extra_guards"])
    wired, unwired = audit(root, policy, evidence=ev)
    unwired = [g for g in unwired if g not in wired_via]
    undeclared = [g for g in unwired if g not in known]
    declared = [g for g in unwired if g in known]
    stale = sorted((set(known) | set(wired_via)) & set(wired))

    print(
        f"[guard-wiring] {len(wired)} wired / {len(unwired)} unwired "
        f"({len(declared)} declared, {len(undeclared)} UNDECLARED, "
        f"{len(wired_via)} via, {len(stale)} stale)"
    )

    dewired = _dewired(root, policy, evidence=ev)
    if dewired:
        print("\n[guard-wiring] ERROR: guard(s) DES-CABLEADOS (estaban wired, ya no):")
        for d in dewired:
            print(f"    {d}")
        print(
            "\n  La asimetria gemela: un guard que perdio su call-site real sigue\n"
            "  pareciendo cableado si otra cosa (prosa, otro fichero) lo menciona.\n"
            "  Restaura el cableado, o si el des-cableado es intencional actualiza\n"
            "  tests/fixtures/guard_wiring_wired_baseline.yaml en este mismo commit."
        )
        return 1

    if declared:
        print("[guard-wiring] declared, each with its owner:")
        for g in declared:
            print(f"    {g}  -> {known[g]}")

    if undeclared:
        print("\n[guard-wiring] ERROR: guard(s) that run NOWHERE and are NOT declared:")
        for g in undeclared:
            print(f"    {g}")
        print(
            "\n  A guard nobody invokes is a norm, not a barrier. WIRE IT into a\n"
            "  self-running path, or declare it in scripts/guard_wiring_policy.yaml\n"
            "  (known_unwired with a ticket, or wired_via with ruta:N + Ancla: `literal` + probe).\n"
            "  El ancla solo comprueba que el literal aparece una vez en codigo;\n"
            "  no comprueba que la linea sea una llamada."
        )
        return 1

    if stale:
        print("\n[guard-wiring] ERROR: stale declaration(s) -- wired now, or gone:")
        for g in stale:
            print(f"    {g}  (declared unwired/via, but it IS wired)")
        print(
            "\n  Remove them from guard_wiring_policy.yaml. A cemetery pre-blesses any\n"
            "  future file with that name -- the exact false-green this module stops."
        )
        return 1

    # WOT-2026-026v: la declaracion existe para ACOTAR la deuda; si su dueno se
    # archiva y el guard sigue sin cablear, la declaracion se vuelve su ESCONDITE
    # y este gate seguia saliendo verde. El criterio es el INVARIANTE (owner
    # archivado + aun sin cablear), nunca un conteo (WOT-2026-024t).
    dest_root, dest_err = _resolve_destino_root(args.project_root, args.workspace_root)
    if dest_root is None:
        # WOT-2026-070k: the SKIP is no longer silent. The orphan-owner check
        # is the ONLY place where unwired-debt ownership is audited; skipping
        # it quietly (stdout, rc=0) hid a real orphan through every close
        # that invoked this guard without --project-root. The check stays
        # skippable (motor-local audits have no destino to consult) but the
        # skip is now a LOUD stderr line, and the canonical close prompt was
        # updated to pass --project-root so the check actually runs there.
        print(
            f"[guard-wiring] WARN SKIP orphan-owner check: {dest_err}. "
            "Pasa --project-root <repo_destino> para auditar la deuda "
            "huerfana (WOT-2026-070k).",
            file=sys.stderr,
        )
    else:
        live, live_err = _live_owner_tickets(dest_root)
        if live is None:
            print(f"[guard-wiring] SKIP orphan-owner check: {live_err}.")
        else:
            orphan_candidates = [g for g in known if g not in stale]
            orphans = _orphan_owners(known, orphan_candidates, live, set(stale))
            if orphans:
                label = "ERROR" if args.strict else "WARN"
                print(
                    f"\n[guard-wiring] {label}: deuda HUERFANA "
                    "-- owner archivado y guard AUN sin cablear:"
                )
                for o in orphans:
                    print(f"    {o}")
                print(
                    "\n  El ticket dueno ya no esta en la cola viva, asi que nadie va a\n"
                    "  cablear este guard: la declaracion dejo de acotar la deuda y paso\n"
                    "  a esconderla. Reabre el ticket, cablea el guard, o re-declaralo\n"
                    "  con un dueno VIVO en scripts/guard_wiring_policy.yaml."
                )
                if args.strict:
                    return 1

    debt = [g for g in declared if not str(known[g]).startswith(_BY_DESIGN)]

    # WOT-2026-042i: entre la deuda (ticket-owned, no BY-DESIGN), separa la
    # NACIDA DESPUES del corte (bloquea siempre) de la grandfathered (solo
    # bajo --strict, comportamiento historico sin cambios).
    guards_map = find_guards(root, policy["extra_guards"])
    new_debt: list[tuple[str, datetime.date]] = []
    old_debt: list[str] = []
    for g in debt:
        path = guards_map.get(g)
        birth = _guard_birth_date(path) if path is not None else None
        if birth is not None and birth > _WIRING_CUTOFF_DATE:
            new_debt.append((g, birth))
        else:
            old_debt.append(g)

    if new_debt:
        print(
            "\n[guard-wiring] ERROR: guard(s) born AFTER the wiring cutoff "
            f"({_WIRING_CUTOFF_DATE.isoformat()}) declared as debt instead of "
            "wired (WOT-2026-042i):"
        )
        for g, birth in new_debt:
            print(f"    {g}  (born {birth.isoformat()}) -> {known[g]}")
        print(
            "\n  A guard born after the cutoff must arrive WIRED or with a\n"
            "  reasoned 'BY-DESIGN:' owner -- declaring ticket-owned debt is no\n"
            "  longer enough for NEW guards; 'declare it' stops being the norm\n"
            "  and becomes the exception. Historical debt (born on/before the\n"
            "  cutoff) stays grandfathered in guard_wiring_policy.yaml."
        )
        return 1

    if args.strict and old_debt:
        print(
            f"\n[guard-wiring] --strict: {len(old_debt)} guard(s) of grandfathered debt count as failure."
        )
        return 1

    if citation_errors:
        print(
            f"\n[guard-wiring] ERROR: {len(citation_errors)} cita(s) de wired_via "
            "en rojo (ver arriba)."
        )
        return 1

    print(
        "[guard-wiring] OK: cada guard sin cablear esta declarado; el baseline se sostiene."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
