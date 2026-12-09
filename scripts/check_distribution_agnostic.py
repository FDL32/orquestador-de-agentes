#!/usr/bin/env python3
r"""Guard: lo que VIAJA no puede nombrar ESTA maquina (WOT-2026-025e / 024z / 025a).

El motor se distribuye a los destinos. Todo fichero versionado que forma parte de
lo distribuido (el denominador de este guard) debe ser AGNOSTICO de la instalacion
concreta: no puede llevar el nombre del workspace activo, el sufijo `_dev` de la
worktree de dogfooding, la raiz de perfiles de usuario ni el username de quien lo
edito. Un literal asi es una FUGA: viaja a cada destino y nombra una maquina que no
es la suya.

Por que este guard, y por que su denominador es EL PUNTO
--------------------------------------------------------
La norma ya estaba escrita (prompts/orchestrator_session_close_full_audit.md,
seccion 3.5: "denominador cerrado, expande skills/, publica el conteo, agujas").
Faltaba el MECANISMO. Y el mecanismo se juega en el DENOMINADOR:

  MANIFEST.distribute tiene 52 entradas no-comentario. 51 son fichero y 1 es un
  DIRECTORIO (`skills/`, que expande a 92 ficheros tracked). La regla ingenua "audita
  solo las entradas que son fichero" audita 51 = 36% y SALTA 92 EN SILENCIO. Ese
  salto silencioso es el defecto de familia 024c ("un guard sin denominador salta
  filas sin avisar"). Aqui NO se distingue fichero de directorio: cada entrada se
  pasa por `git ls-files -- <entrada>`, que expande el directorio sola. 52 -> 143.

FAIL-CLOSED (precedente: el parche de check_commit_worktree.py, 2026-07-14)
--------------------------------------------------------------------------
Si git no esta en el PATH, si `git ls-files` devuelve rc!=0, o si el denominador
sale VACIO -> stderr + exit 1. Un `git ls-files` que funciona sobre un repo con un
MANIFEST no vacio SIEMPRE nombra algo; un denominador vacio solo puede ser un fallo
de la consulta. Nunca exit 0 por ignorancia.

PUBLICA EL DENOMINADOR SIEMPRE (tambien en exit 1). "<N> entradas -> <M> ficheros
versionados auditados". Un probe que no publica su denominador no es una barrera:
no puedes distinguir "0 fugas sobre 143" de "0 fugas sobre 0".

La aguja username: derivada, NUNCA escrita en disco
---------------------------------------------------
El username de esta maquina no puede vivir en un YAML versionado (seria PII, la
regresion que WOT-2026-025a cerro). Se deriva con getpass.getuser() en runtime. Si
el usuario es generico (ci/root/runner/...) o no llega a 4 chars, la aguja se SALTA
con un aviso EXPLICITO, nunca un verde silencioso. Env AGNOSTIC_EXTRA_USERNAMES
(coma-separado) anade usernames -> permite EJERCER la rama activa en test sin
depender de quien corra. El match usa \b...\b para no casar dentro de otra palabra.

El aviso NOMBRA SU CAUSA (WOT-2026-055v): "usuario generico: <tokens>" y/o
"longitud < 4: <tokens>", cada una con los tokens que descarto. Antes era un
mensaje unico que siempre decia "usuario generico" y nombraba al usuario LOCAL,
aunque el descarte fuera por longitud o el token viniera del env -- un diagnostico
que acusa a la causa equivocada manda a mirar donde no es, y las dos causas piden
acciones OPUESTAS (renombrar/exportar env, frente a nada que el usuario pueda
hacer). Ver el docstring de `resolve_username_needle` para el limite MEDIDO del
umbral de longitud como proxy, y por que sustituirlo no es trivial.

ALLOWLIST con dueno y deteccion de STALE (patron guard_wiring_policy)
--------------------------------------------------------------------
Un hit se exime SOLO si (file, needle, match) coincide EXACTO con una entrada de la
allowlist, donde `match` es el TEXTO de la linea eximida. Si una entrada YA NO
produce hit (linea borrada o editada) la exencion es STALE -> exit 1: una exencion
no puede sobrevivir a la linea que la justificaba.

El ancla es el texto y NO el numero de linea (WOT-2026-026r): el ordinal derivaba
solo -- una edicion aguas arriba desplazaba la linea, la exencion quedaba stale y
la suite se ponia roja por un cambio que no tocaba la fuga. El texto se mueve CON
su linea. Y no se trunca: comparar por un prefijo haria colisionar dos lineas
distintas, que es el matching fuzzy que este guard NO admite.

Antes: se corre desde cualquier sitio; resuelve el motor desde la ruta del fichero.
Despues: exit 0 = ninguna aguja tiene hits sin eximir sobre el denominador entero.
         exit 1 = hay una fuga, el denominador no se construye, o la allowlist esta
         stale. Siempre publica el denominador.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml


MOTOR_ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = MOTOR_ROOT / "scripts" / "distribution_agnostic_policy.yaml"

# Usuarios genericos de CI/servicio: no identifican a una persona -> la aguja
# username no aplica (no es PII y un match seria ruido). Se compara en minusculas.
_GENERIC_USERS = frozenset(
    {"ci", "root", "runner", "administrator", "user", "admin", ""}
)


# --------------------------------------------------------------------- policy I/O
def load_policy(path: Path | None = None) -> dict:
    path = path or POLICY_PATH
    if not path.exists():
        return {"needles": {}, "allowlist": []}
    data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace")) or {}
    return {
        "needles": data.get("needles") or {},
        "allowlist": data.get("allowlist") or [],
    }


# ------------------------------------------------------------------ denominator
def _git_ls_files(root: Path, entry: str) -> tuple[int, list[str]]:
    """(returncode, matched tracked paths) for `git ls-files -- <entry>`. A
    directory entry (skills/) expands to every tracked file under it -- git does
    it, so we never special-case directories. shell=False, never $? after a pipe."""
    git = shutil.which("git")
    if git is None:
        return 1, []
    try:
        p = subprocess.run(  # noqa: S603 - git resuelto por shutil.which, args fijos
            [git, "ls-files", "--", entry],
            capture_output=True,
            text=True,
            cwd=str(root),
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, []
    files = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
    return p.returncode, files


def manifest_entries(root: Path) -> list[str]:
    """Non-comment, non-blank lines of MANIFEST.distribute (52 today)."""
    manifest = root / "MANIFEST.distribute"
    if not manifest.exists():
        return []
    out: list[str] = []
    for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


def build_denominator(root: Path) -> tuple[int, list[str], str | None]:
    """Return (n_entries, sorted tracked files, error_or_None).

    Fail-closed: git missing / rc!=0 / empty result -> error string, never a
    silently short denominator. Directories expand via git ls-files (skills/->92)."""
    entries = manifest_entries(root)
    if not entries:
        return 0, [], "MANIFEST.distribute is missing or has no non-comment entries"
    files: set[str] = set()
    for e in entries:
        rc, matched = _git_ls_files(root, e)
        if rc != 0:
            return (
                len(entries),
                [],
                f"`git ls-files -- {e}` failed (rc={rc}; is git on PATH and is "
                f"{root} a repo?)",
            )
        files.update(matched)
    if not files:
        return (
            len(entries),
            [],
            "denominator is EMPTY -- a working `git ls-files` over a non-empty "
            "MANIFEST always names something; refusing to audit 0 files as if green",
        )
    return len(entries), sorted(files), None


def build_tests_denominator(root: Path) -> tuple[list[str], str | None]:
    """Return tracked tests/ paths and an execution error, if any.

    Before: ``root`` identifies the motor repository whose tracked tests are
        part of the agnosticism scope.
    During: query ``git ls-files -- tests`` independently of MANIFEST.distribute.
        An empty result is valid for synthetic repositories; a failed git query
        is an audit error.
    After: return sorted tracked paths and ``None`` on success, or an error
        message when git cannot execute the query.
    """
    rc, files = _git_ls_files(root, "tests")
    if rc != 0:
        return (
            [],
            f"`git ls-files -- tests` failed (rc={rc}; is git on PATH and is {root} a repo?)",
        )
    return sorted(set(files)), None


# --------------------------------------------------------------------- needles
def format_skip_reason(generic: list[str], too_short: list[str]) -> str:
    """Mensaje de SKIP que nombra CADA causa con los tokens que descarto.

    Before: `generic` y `too_short` son los candidatos rechazados por cada motivo
        (pueden solaparse en una misma llamada: un usuario generico y un token
        corto del env). Listas vacias = no hubo candidato ninguno.
    During: compone una clausula por causa OCURRIDA, con sus tokens ordenados y
        deduplicados. No inventa causas que no se dieron.
    After: devuelve la cadena `SKIPPED (...)`. Nunca lanza.

    Existe como funcion propia por dos razones: baja la complejidad de
    `resolve_username_needle` bajo el limite de ruff (C901), y hace la tabla de
    causas testeable sin montar un repo ni parchear `getpass`.
    """
    causes: list[str] = []
    if generic:
        joined = ", ".join(repr(g) for g in sorted(set(generic)))
        causes.append(f"usuario generico: {joined}")
    if too_short:
        joined = ", ".join(repr(t) for t in sorted(set(too_short)))
        causes.append(f"longitud < 4: {joined}")
    if not causes:
        causes.append("no hay username resoluble")
    return f"SKIPPED ({'; '.join(causes)})"


def resolve_username_needle() -> tuple[re.Pattern | None, str]:
    """(compiled \\b<user>\\b regex | None, message). None + 'SKIPPED' when no
    candidate survives. AGNOSTIC_EXTRA_USERNAMES lets a test exercise the ACTIVE
    branch without depending on the machine's real user (and without writing it to
    disk).

    EL MENSAJE DE SKIP DISTINGUE SUS DOS CAUSAS (WOT-2026-055v, 2026-08-13)
    ----------------------------------------------------------------------
    Un candidato se descarta por DOS motivos distintos -- ser un usuario generico
    de CI/servicio, o no llegar al umbral de longitud-- y el mensaje unico anterior
    los confundia: decia siempre "usuario generico: <u>" y ademas nombraba al
    usuario LOCAL aunque el token descartado viniera del env. Cazado midiendo con
    el token 'bus' (3 chars, presente 332 veces en el denominador): el skip fue por
    LONGITUD y el mensaje acuso al usuario local de generico.

    Importa porque las dos causas piden ACCIONES OPUESTAS: un usuario generico se
    resuelve renombrando al usuario o exportando el env; un token corto NO se
    resuelve asi, y quien lea el mensaje equivocado ira a mirar donde no es. Un
    diagnostico que nombra la causa falsa es peor que no dar diagnostico.

    LIMITE DECLARADO del umbral (medido, no resuelto aqui): `len >= 4` es un PROXY
    de "¿este token colisiona con el corpus?" y falla en las DOS direcciones. Sobre
    los 144 ficheros del denominador real: de los 17.576 tokens de 3 letras, 551
    (3,13%) aparecen como palabra completa; de los 456.976 de 4 letras, 964 (0,21%).
    O sea que el umbral admite `test` (213 apariciones) y `path` (788) mientras
    bloquea tokens de 3 letras que no aparecen NUNCA. Sustituirlo por la medicion
    directa NO es trivial: "colisiona con el denominador" y "hay fuga" son la MISMA
    consulta, asi que medirla aqui autodesactiva la aguja justo cuando hay algo que
    reportar (probado y revertido en esta misma sesion; lo caza
    `test_username_active_via_env_catches`). Haria falta un corpus EXTERNO al
    denominador, que es diseno nuevo. Esta funcion solo arregla el DIAGNOSTICO.
    """
    users: list[str] = []
    generic: list[str] = []
    too_short: list[str] = []

    def _classify(tok: str) -> None:
        if not tok:
            return
        if tok.lower() in _GENERIC_USERS:
            generic.append(tok)
        elif len(tok) < 4:
            too_short.append(tok)
        else:
            users.append(tok)

    try:
        u = getpass.getuser()
    except Exception:
        u = ""
    _classify(u)
    extra = os.environ.get("AGNOSTIC_EXTRA_USERNAMES", "")
    for tok in extra.split(","):
        _classify(tok.strip())

    users = sorted(set(users))
    if not users:
        return None, format_skip_reason(generic, too_short)
    pat = "|".join(re.escape(x) for x in users)
    return re.compile(r"\b(?:" + pat + r")\b", re.IGNORECASE), f"activa para {users}"


def _read_one_file_lines(root: Path, file_path: str) -> list[str] | None:
    """Read one tracked file or return ``None`` when it cannot be read.

    Before: ``root`` and ``file_path`` identify one tracked denominator file.
    During: read bytes and decode invalid UTF-8 with replacement.
    After: return split lines, or ``None`` so the audit can report the file.
    """
    try:
        txt = (root / file_path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    return txt.splitlines()


def _read_file_lines(root: Path, files: list[str]) -> dict[str, list[str] | None]:
    """Read each denominator file once for reuse across all needles.

    Before: ``root`` and ``files`` identify the tracked denominator to audit.
    During: read bytes and decode with replacement, retaining ``None`` for an
        unreadable tracked file so the caller can report it as a hit.
    After: return one split-lines value per tracked path, including unreadable
        paths, without silently dropping any file.
    """
    lines_by_file: dict[str, list[str] | None] = {}
    for f in files:
        lines_by_file[f] = _read_one_file_lines(root, f)
    return lines_by_file


def scan_needle(
    root: Path,
    files: list[str],
    rx: re.Pattern,
    file_lines: dict[str, list[str] | None] | None = None,
) -> list[tuple[str, int, str]]:
    """(file, 1-based line, line text) for every match.

    Reading is robust: bytes + decode(errors='replace') means a non-UTF-8 file
    is audited degraded, never skipped. ``file_lines`` lets ``audit`` reuse one
    read cache across every needle without changing the three-argument API.
    """
    hits: list[tuple[str, int, str]] = []
    file_lines = file_lines or _read_file_lines(root, files)
    for f in files:
        lines = file_lines[f]
        if lines is None:
            # Un fichero tracked que no se puede leer es en si mismo un problema:
            # lo reportamos como una "linea" para que no desaparezca en silencio.
            hits.append((f, 0, "<no se pudo leer el fichero>"))
            continue
        for i, line in enumerate(lines, 1):
            if rx.search(line):
                # WOT-2026-026r: el hit conserva la linea ENTERA. El `[:100]` que
                # habia aqui era solo para IMPRIMIR; desde que el texto es tambien
                # el ANCLA de la allowlist, truncarlo hace COLISIONAR dos lineas
                # distintas que comparten los primeros 100 caracteres -- el
                # matching fuzzy que la ficha declara NON-GOAL, y con el una fuga
                # real quedaria eximida por la exencion de otra linea. El recorte
                # vive ahora en el punto de impresion (`_ellipsis`).
                hits.append((f, i, line.strip()))
    return hits


# --------------------------------------------------------------------- allowlist
def _norm(p: str) -> str:
    return p.replace("\\", "/").strip()


# El ancla de la allowlist es la linea ENTERA: solo se normaliza la indentacion,
# que no debe formar parte del contrato. NO se trunca -- el recorte a 100 chars es
# de PRESENTACION, y aplicarlo a la comparacion volveria FUZZY un matching que la
# ficha exige exacto (hallazgo F5 del review adversarial, medido con un probe de
# colision: dos lineas con el mismo prefijo de 100 chars se eximian entre si).
_DISPLAY_TRUNC = 100


def _norm_match(text: str) -> str:
    return text.strip()


def _ellipsis(text: str) -> str:
    """Recorta SOLO para imprimir; nunca para comparar (WOT-2026-026r, F5)."""
    return text if len(text) <= _DISPLAY_TRUNC else text[:_DISPLAY_TRUNC] + "..."


def partition_hits(
    needle: str,
    hits: list[tuple[str, int, str]],
    allowlist: list[dict],
) -> tuple[list[tuple[str, int, str]], set[int]]:
    """Split hits into (not_exempt, indices of allowlist entries that fired).

    An entry exempts a hit iff (file, needle, match) match EXACTLY, where ``match``
    is the TEXT of the exempted line -- never its ordinal (WOT-2026-026r).

    Anclar en `line:` obligaba a mantener a mano un numero que caduca SOLO: medido
    en la ficha, anadir un comentario aguas arriba en install_agent_system.py
    desplazo el codigo 12 lineas, la exencion quedo STALE y la suite se puso ROJA
    por un cambio que NO tocaba la fuga. El `needle` y el TEXTO ya identifican la
    meta-mencion sin depender de donde caiga en el fichero.

    La mitad que NO se pierde: el matching sigue siendo EXACTO, asi que borrar o
    editar la linea eximida deja la entrada sin disparar -> STALE -> FALLA. Se
    cambia el ancla, no se relaja el criterio (NON-GOAL explicito de la ficha).

    CARDINALIDAD (hallazgo del review adversarial). El ordinal era unico POR
    CONSTRUCCION: eximia una linea y solo una. El texto no lo es, asi que una
    entrada podria eximir N ocurrencias identicas y una fuga real quedaria tapada
    por la exencion de su gemela. Para no relajar nada, una entrada exime UNA
    ocurrencia por defecto; si la meta-mencion aparece legitimamente varias veces,
    se declara `count: N` EXPLICITAMENTE. Las ocurrencias que exceden el cupo se
    reportan como fuga, y un cupo que SOBRA deja la entrada STALE.

    Esa ultima mitad no es adorno: `fired` significa "la entrada consumio su cupo
    ENTERO", no "disparo al menos una vez". Un `count: 5` con 1 ocurrencia viva
    dejaria 4 unidades de permiso LATENTES que eximirian en silencio futuras lineas
    identicas -- una relajacion no declarada del guard, justo el NON-GOAL de la
    ficha. Al no marcarse como fired, cae en `stale_allowlist` y FALLA, que es el
    aviso de que el cupo declarado ya no corresponde a la realidad.
    """
    entries = [
        (idx, e, _norm(str(e.get("file", ""))), _norm_match(e.get("match", "")))
        for idx, e in enumerate(allowlist)
        if e.get("needle") == needle
    ]
    # `count` ausente = 1. Un `count: 0` (o negativo) NO se silencia coercionandolo
    # a 1: se respeta como cupo 0, de modo que la entrada no exime nada y sale
    # STALE -- declarar un cupo nulo es una entrada muerta, no una exencion.
    quota: dict[int, int] = {
        idx: max(0, int(e.get("count", 1) or 0)) for idx, e, _f, _m in entries
    }
    remaining = dict(quota)
    by_key: dict[tuple[str, str], int] = {
        (f, mtext): idx for idx, _e, f, mtext in entries
    }

    not_exempt: list[tuple[str, int, str]] = []
    for f, ln, text in hits:
        idx = by_key.get((_norm(f), _norm_match(text)))
        if idx is not None and remaining.get(idx, 0) > 0:
            remaining[idx] -= 1
        else:
            # sin entrada, o la entrada ya agoto su cupo declarado
            not_exempt.append((f, ln, text))
    # Solo cuenta como "viva" la entrada que agoto su cupo COMPLETO.
    fired = {idx for idx, left in remaining.items() if quota[idx] > 0 and left == 0}
    return not_exempt, fired


def stale_allowlist(allowlist: list[dict], all_fired: set[int]) -> list[dict]:
    """Allowlist entries that never matched a hit -> STALE (line moved/deleted)."""
    return [e for i, e in enumerate(allowlist) if i not in all_fired]


# --------------------------------------------------------------------- audit
def audit(root: Path, policy: dict | None = None) -> tuple[int, list[str]]:
    """Return (exit_code, output_lines). Publishes the denominator on every path."""
    policy = policy or load_policy()
    needles = policy["needles"]
    allowlist = policy["allowlist"]
    out: list[str] = []

    # WOT-2026-070n (hallazgo MiMo, ronda delta P38): se calcula y publica ANTES del
    # denominador principal para que DoD (b) ("publica ese denominador en su salida")
    # se cumpla en TODAS las ramas, incluida la de error del manifest -- un `return`
    # temprano por manifest ausente/vacio ya no deja el denominador de tests/ sin
    # calcular ni publicar en silencio.
    tests_files, tests_err = build_tests_denominator(root)
    out.append(
        f"[dist-agnostic] tests/: {len(tests_files)} ficheros versionados auditados "
        "(alcance ampliado WOT-2026-070n)"
    )

    n_entries, files, err = build_denominator(root)
    if err is not None:
        out.append(f"[dist-agnostic] ERROR: {err}")
        out.append(
            f"[dist-agnostic] {n_entries} entradas -> 0 ficheros versionados auditados "
            "(FAIL-CLOSED)"
        )
        return 1, out

    if tests_err is not None:
        out.append(f"[dist-agnostic] ERROR: {tests_err}")
        return 1, out

    out.append(
        f"[dist-agnostic] {n_entries} entradas -> {len(files)} ficheros versionados "
        "auditados"
    )

    files = sorted(set(files).union(tests_files))

    # username needle: resolved at runtime, never from the versioned policy.
    uname_rx, uname_msg = resolve_username_needle()
    file_lines = _read_file_lines(root, files)

    all_fired: set[int] = set()
    total_unexempt = 0
    stale = False

    ordered = [*needles.items(), ("username", None)]
    for name, spec in ordered:
        if name == "username":
            if uname_rx is None:
                out.append(f"[dist-agnostic] aguja username: {uname_msg}")
                continue
            rx = uname_rx
        else:
            rx = re.compile(spec["pattern"], re.IGNORECASE)
        hits = scan_needle(root, files, rx, file_lines)
        not_exempt, fired = partition_hits(name, hits, allowlist)
        all_fired |= fired
        total_unexempt += len(not_exempt)
        suffix = f" ({uname_msg})" if name == "username" else ""
        out.append(
            f"[dist-agnostic] aguja {name}: {len(not_exempt)} hits "
            f"({len(fired)} eximidos){suffix}"
        )
        for f, ln, text in not_exempt:
            out.append(f"      {f}:{ln}: {_ellipsis(text)}")

    stale_entries = stale_allowlist(allowlist, all_fired)
    if stale_entries:
        stale = True
        out.append("")
        out.append("[dist-agnostic] ERROR: allowlist STALE (no producen hit; la linea")
        out.append(
            "  eximida se borro o cambio -- la exencion no sobrevive a su justificacion):"
        )
        out.extend(
            f"      {e.get('file')} needle={e.get('needle')} "
            f"match={_ellipsis(str(e.get('match', '')))!r}"
            for e in stale_entries
        )

    if total_unexempt or stale:
        if total_unexempt:
            out.append("")
            out.append(
                "[dist-agnostic] ERROR: lo que viaja no puede nombrar esta maquina."
            )
            out.append(
                "  Des-hardcodea la fuga (habla del ROL, no del NOMBRE; precedente en"
            )
            out.append(
                "  prompts/manager_review.md), o si es una meta-mencion legitima"
            )
            out.append(
                "  declara la exencion en scripts/distribution_agnostic_policy.yaml."
            )
        return 1, out

    out.append(
        "[dist-agnostic] OK: ninguna aguja nombra esta maquina en lo distribuido."
    )
    return 0, out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--motor-root", default=str(MOTOR_ROOT))
    args = ap.parse_args(argv)
    root = Path(args.motor_root).resolve()
    code, lines = audit(root)
    stream = sys.stderr if code else sys.stdout
    for ln in lines:
        print(ln, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
