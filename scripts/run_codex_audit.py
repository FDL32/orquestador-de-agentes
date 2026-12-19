"""Run a Codex M4-recipe audit invocation and validate its output by CONTENT.

Before:
    - `codex` (the ChatGPT/Codex CLI, shim `codex.cmd` on Windows, bare
      `codex` on POSIX) is resolvable on PATH, or an explicit executable is
      injected via `codex_executable` / `--codex-executable` for testing.
    - Caller has a prompt string ready, either literal (`--prompt`), from a
      file (`--prompt-file`), or piped via stdin (default when neither flag
      is given and stdin is not a TTY).
During:
    - WOT-2026-046c (barrera de privacidad): this file is the SECOND exit of
      the motor toward an external backend (the first is
      `ensemble_dispatch.send_to_profile`), and until that ticket it shipped
      WITHOUT the barrier: the AST guard auditing `privacy_preflight` call
      sites only read `ensemble_dispatch.py`, so it stayed green while this
      exit was unprotected. `run_codex_audit` now calls the SAME
      `privacy_preflight` (lazy-imported from `ensemble_dispatch`, keeping
      this helper thin and M4 intact -- the Popen recipe is NOT delegated)
      BEFORE touching the subprocess. If the barrier cannot be imported the
      send is blocked too (fail-closed). Default sensitivity of this exit is
      `public` -- the same classification the ensemble profiles give review
      bundles -- and the barrier still bites on CONTENT (credential
      assignment, opaque high-entropy tokens) and on ROUTES
      (`ensemble_private_roots`); declaring `--data-sensitivity private|
      secret` aborts unless the codex backend carries `trusted: true` in
      agents.json. Absent sensitivity remains `private` inside
      `privacy_preflight`: this default is the contract of ONE call site,
      not a weakening of the barrier.
    - Builds the "M4" command around `codex exec`:
      `codex exec --sandbox read-only --skip-git-repo-check
      -c service_tier=fast -` (the trailing `-` sentinel tells `codex exec`
      to read the prompt from STDIN instead of argv). The prompt text is
      NOT part of argv: on Windows, `CreateProcess` has a ~32KB command-line
      limit ([WinError 206]), which a large audit prompt can exceed if
      passed positionally (reproduced in auditoria 19219, contrato+objetivo
      ~35KB).
    - After `privacy_preflight` allows the original prompt, computes
      `prompt_envio = redact_payload_text(prompt)`, then launches it with
      `subprocess.Popen(..., stdin=subprocess.PIPE,
      stdout=PIPE, stderr=PIPE, text=True, shell=False, encoding="utf-8",
      errors="replace")`, mirroring the productive shape measured in
      `scripts/ensemble_dispatch.py::_transport_agent` (Windows
      pipe-inheritance hang, 2026-07-16 smoke), and delivers `prompt_envio`
      via `proc.communicate(input=prompt_envio, timeout=timeout)`. When `repo_root`
      is given (keyword-only, `str | Path | None`, default `None`), it is
      passed as `cwd=repo_root` to that `Popen` call, so `codex exec`'s own
      `rg`/`git grep` resolve relative paths against that tree instead of
      the parent process's inherited cwd (WOT-2026-038l: an agent with a
      filesystem must be told WHERE to search, not just WHAT to analyze).
      When `repo_root is None`, `cwd=` is NOT passed at all (today's
      inherited-cwd behavior is preserved exactly) and a single warning is
      emitted to STDERR noting that codex will see the inherited parent
      cwd; the warning never fires when `repo_root` is given, and never
      goes to STDOUT.
    - On `subprocess.TimeoutExpired`, kills the FULL process tree (Windows:
      `taskkill /T /F`; POSIX: `os.kill(pid, SIGKILL)`) before raising,
      replicating the minimal shape of
      `scripts/ensemble_dispatch.py::_kill_process_tree` (not imported: that
      module pulls in `agents_config` + sys.path mutation at import time,
      which is unwanted weight for this narrow helper).
After:
    - Returns a structured dict: `returncode` (int), `stdout` (str),
      `stdout_bytes` (int, `len(stdout.encode("utf-8", errors="replace"))`),
      `ok` (bool), `reason` (str), `failure_mode` (`str | None`).
    - `failure_mode` distinguishes an EXHAUSTED QUOTA from a generic
      failure (WOT-2026-027g). The quota banner goes to STDERR while stdout
      stays non-empty, so the "0 bytes = dead" rule below never fires for
      it and the bare returncode cannot tell it apart from a crash.
    - CEM hard-won lesson encoded here: exit code is NOT the verdict (codex
      can exit 0 on an Auth Error). The caller must validate by CONTENT.
      Per CEM, 0 bytes of stdout means the backend is DEAD (529), regardless
      of returncode. That case is UNAMBIGUOUS: this helper raises
      `CodexAuditEmptyOutputError` (a `RuntimeError` subclass) instead of
      returning `ok=False`, so a caller cannot silently ignore it by
      forgetting to check a dict key. All other outcomes (non-empty stdout,
      any returncode) return normally with `ok` reflecting `returncode == 0`
      and `reason` explaining the verdict.
    - CLI (`main`): exit 0 on non-empty output regardless of the wrapped
      command's own returncode (the wrapped returncode is reported in the
      printed JSON, per "exit code is not the verdict"); exit 2 on the
      0-bytes/dead case; exit 1 on invocation errors (e.g. codex binary not
      found, timeout) and on the privacy block (`BLOCKED:` prefix on stderr,
      WOT-2026-046c — distinguishable by prefix; rc choice serialized with
      WOT-2026-046d, which owns the general BLOCKED-vs-crash rc split).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path


DEFAULT_CODEX_EXECUTABLE = "codex.cmd" if os.name == "nt" else "codex"
DEFAULT_TIMEOUT = 300
M4_ARGS = [
    "exec",
    "--sandbox",
    "read-only",
    "--skip-git-repo-check",
    "-c",
    "service_tier=fast",
]


# WOT-2026-027g: patrones de CUOTA AGOTADA en stderr. El banner real medido
# en vivo (2026-07-21, 8 invocaciones consecutivas) es "You have hit your
# usage limit."; los otros dos cubren las variantes de rate-limit/quota que
# emite la misma familia de backends. Se casan sobre stderr en minusculas.
#
# Por que hace falta un detector y no basta el rc: en este fallo stdout NO
# queda vacio (codex ya habia emitido texto), asi que el contrato "0 bytes =
# backend muerto" no lo caza, y el rc=1 es indistinguible del de un crash
# cualquiera. Sin mirar el PATRON de stderr, cuota y panic son el mismo
# fallo generico.
# "quota" a SECAS no esta en la lista a proposito (hallazgo convergente de las
# lentes deepseek y gemma4, CONFIRMADO midiendo: casaba "disk quota exceeded"
# y "user quota configuration invalid", que no son cuota de backend). Se exige
# el termino acompanado, que es como lo emiten los backends reales.
_QUOTA_STDERR_PATTERNS = (
    "usage limit",
    "quota exceeded",
    "quota reached",
    "out of quota",
    "insufficient quota",
    "rate limit",
)

# Frases de cuota que NO son de backend cuando aparecen con este SUJETO
# (disco/fs/inodos). Se evaluan DENTRO de la misma linea diagnostica, nunca
# sobre el stderr entero.
_NOT_BACKEND_QUOTA_CONTEXTS = (
    "disk quota",
    "disk space",
    "quota configuration",
    "filesystem quota",
    "inode",
)

# Prefijos que marcan una linea de DIAGNOSTICO del proceso, por oposicion al
# cuerpo (que en codex incluye el prompt ECHOADO). Ver `_diagnostic_lines`.
_DIAGNOSTIC_LINE_PREFIXES = (
    "error:",
    "warning:",
    "fatal:",
    "stream error:",
)

# Separador con el que `codex exec` delimita las secciones de su stderr:
#   cabecera / -------- / user + PROMPT ECHOADO / -------- / salida y errores
# Se compara como LINEA COMPLETA (tras strip), NUNCA como substring: una
# linea diagnostica legitima puede CONTENER guiones sin ser un separador
# (endurecimiento pedido por Codex en la fase 3 del review, verificado
# midiendo: `ERROR: quota exceeded -------- fin` se perdia).
_CODEX_SECTION_SEPARATOR = "--------"


def _strip_echoed_prompt(stderr: str) -> str:
    """Descarta la SECCION del prompt echoado, conservando el resto.

    Before: `stderr` crudo.
    During: localiza las lineas que son EXACTAMENTE el separador (comparado
        tras `strip()`, nunca como substring) y descarta el material
        AUDITADO segun cuantas haya:
          - >=2 separadores (forma real de `codex exec`): elimina el bloque
            entre el PRIMERO y el SEGUNDO, que es donde va el prompt
            echoado, y conserva cabecera + salida real. No se usa "lo que
            va tras el ULTIMO" porque un separador dentro de la seccion
            final se comeria un banner de cuota REAL (borde de Codex,
            reproducido antes de corregir).
          - exactamente 1 separador: se descarta TODO lo anterior a el. Es
            el caso del test que pidio Codex, donde el log citado precede
            al unico separador.
          - 0 separadores: no se recorta nada (otro backend, stderr
            desnudo); el filtro de prefijo sigue gobernando.
    After: retorna el texto sin el material auditado.

    DEUDA DECLARADA (owner: WOT-2026-027u) -- se PARA aqui a proposito.
    Este detector lleva cuatro capas (patron -> exclusion por contexto ->
    anclaje por linea -> recorte por seccion) y cada capa cerro un borde
    abriendo otro. El borde vivo: si una linea del material auditado
    CONTIENE el separador incrustado (`ERROR: x -------- fin`), la
    deteccion de separadores se desalinea, y las dos variantes posibles
    (comparar la linea COMPLETA o por SUBSTRING) pierden un banner real en
    casos distintos: no hay opcion sin coste, hay que elegir cual falso
    prefieres. Seguir puliendo aqui es disenar un parser del formato de
    salida de codex, no arreglar un helper (STOP de degeneracion,
    AGENTS.md).
    Se acepta el residuo porque hoy NINGUN consumidor automatiza sobre
    `failure_mode` (verificado por grep): el coste es una etiqueta menos
    precisa en un JSON que lee una persona. Criterio de salida de la
    deuda: si `failure_mode` pasa a gobernar una decision automatica
    (reintento, rotacion de backend), esto deja de ser aceptable y hay
    que parsear la salida de codex con su contrato real, no por
    heuristica.
    """
    lines = (stderr or "").splitlines()
    sep_idx = [
        i for i, line in enumerate(lines) if line.strip() == _CODEX_SECTION_SEPARATOR
    ]
    if not sep_idx:
        return stderr or ""
    if len(sep_idx) == 1:
        return "\n".join(lines[sep_idx[0] + 1 :])
    first, second = sep_idx[0], sep_idx[1]
    return "\n".join(lines[:first] + lines[second + 1 :])


def _diagnostic_lines(stderr: str) -> list[str]:
    """Lineas de DIAGNOSTICO del stderr, descartando el cuerpo echoado.

    Before: `stderr` es el texto crudo capturado del proceso.
    During: (1) RECORTA por ESTRUCTURA con `_strip_echoed_prompt`: elimina
        la seccion comprendida entre los DOS primeros separadores, que es
        donde `codex exec` echoa el prompt, y conserva cabecera + salida
        real. Sin dos separadores (otro backend, stderr desnudo) no recorta
        nada. (2) De ese resto, conserva las lineas que empiezan por un
        prefijo de `_DIAGNOSTIC_LINE_PREFIXES`, ignorando sangria.
    After: retorna la lista de lineas diagnosticas en minusculas (vacia si
        no hay ninguna).

    POR QUE EXISTE (dos hallazgos de Codex en el MANAGER_REVIEW de
    WOT-2026-027g, ambos verificados midiendo): `codex exec` ECHOA el
    prompt ENTERO por stderr. Tratarlo como BOLSA DE TEXTO fallaba en las
    dos direcciones -- falso POSITIVO si el material auditado mencionaba
    "usage limit", falso NEGATIVO si mencionaba "disk quota"--. Anclar por
    PREFIJO cerro casi todo, pero Codex encontro el residuo en su
    re-review: un LOG CITADO dentro del material auditado tambien empieza
    por `ERROR:`, asi que se colaba como diagnostico. Se midio contra el
    bundle de review de ESTE mismo ticket: 9 lineas suyas pasaban el filtro
    de prefijo. El recorte por SEPARADOR lo cierra por construccion, no por
    adivinar el contenido: el material citado vive en otra seccion.

    RESIDUO DECLARADO: si un backend emitiese un banner de cuota SIN
    prefijo diagnostico, o no usara separadores, se clasificaria como fallo
    generico (falso NEGATIVO conservador). Se acepta a proposito: hoy
    ningun consumidor automatiza sobre `failure_mode` (verificado por grep),
    asi que el coste es una etiqueta menos precisa en un JSON que lee una
    persona, nunca una decision automatica equivocada.
    """
    text = _strip_echoed_prompt(stderr)
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip().lower()
        if line.startswith(_DIAGNOSTIC_LINE_PREFIXES):
            lines.append(line)
    return lines


def _detect_failure_mode(stderr: str) -> str | None:
    """Clasifica el stderr en un failure_mode conocido, o None.

    Before: `stderr` es el texto capturado del proceso (puede ser vacio).
    During: casa en minusculas contra `_QUOTA_STDERR_PATTERNS`; no toca red
        ni disco.
    After: retorna `"quota"` si ALGUNA linea DIAGNOSTICA anuncia cuota de
        backend agotada, `None` en cualquier otro caso (stderr vacio, fallo
        generico con el mismo returncode, cuota que no es de backend --de
        disco/fs--, o mencion de cualquiera de esos terminos en el cuerpo
        echoado). La distincion es por CONTENIDO y POR LINEA, nunca por rc
        ni por la mera presencia de stderr.

        UNIDAD DE DECISION = LA LINEA, no el stderr entero (hallazgo de
        Codex, verificado midiendo): `codex exec` echoa el prompt completo
        por stderr, asi que una busqueda global se contamina con el
        material bajo revision en AMBAS direcciones. Cada linea diagnostica
        se juzga sola: si nombra un sujeto no-backend (disco, fs, inodos)
        no cuenta, y si no, basta un patron de cuota para clasificar. Asi
        "disk quota exceeded" y "quota exceeded for this organization"
        pueden convivir en el mismo stderr y solo la segunda decide.
    """
    for line in _diagnostic_lines(stderr):
        if any(context in line for context in _NOT_BACKEND_QUOTA_CONTEXTS):
            continue
        if any(pattern in line for pattern in _QUOTA_STDERR_PATTERNS):
            return "quota"
    return None


class CodexAuditEmptyOutputError(RuntimeError):
    """Raised when the codex invocation produced 0 bytes of stdout.

    Per CEM: 0 bytes of output means the backend is DEAD (529), even if the
    process exited with returncode 0. Exit code is not the verdict; content
    is. Callers MUST handle this exception explicitly rather than trusting a
    dict-shaped `ok` flag that could be overlooked.
    """


class CodexAuditBlockedError(RuntimeError):
    """Raised when the privacy barrier refuses the send (WOT-2026-046c).

    Before: `run_codex_audit` is about to ship `prompt` toward the codex
        backend.
    During: `privacy_preflight` (the SAME barrier
        `ensemble_dispatch.send_to_profile` runs, fail-closed) rejects the
        payload, or it cannot be imported at all -- absence of the barrier is
        itself a block, never an invitation to send unguarded.
    After: raises with a diagnostic `reason` that NEVER echoes the payload;
        no subprocess was created, no network was touched.
    """


def _kill_process_tree(pid: int) -> None:
    """Kill the FULL process tree of `pid` (Windows: taskkill /T /F).

    Minimal replica of `scripts/ensemble_dispatch.py::_kill_process_tree`
    (not imported to avoid that module's import-time sys.path mutation and
    `agents_config` dependency). Same rationale: `codex exec` via the
    `.cmd` shim on Windows spawns `node.exe`, which inherits the pipes; a
    plain kill of the direct child leaves `communicate()` blocked forever
    waiting on EOF from the surviving descendant (measured 2026-07-16).
    """
    if os.name == "nt":
        taskkill = (
            Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
            / "System32"
            / "taskkill.exe"
        )
        subprocess.run(  # noqa: S603
            [str(taskkill), "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            timeout=30,
            shell=False,
        )
    else:  # pragma: no cover -- non-Windows branch
        import contextlib
        import signal

        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def run_codex_audit(
    prompt: str,
    *,
    codex_executable: str = DEFAULT_CODEX_EXECUTABLE,
    timeout: int = DEFAULT_TIMEOUT,
    extra_args: list[str] | None = None,
    repo_root: str | Path | None = None,
    sensitivity: str | None = None,
) -> dict:
    """Run `codex exec` with the M4 recipe and validate output by content.

    Before: `codex_executable` must be resolvable (bare name via PATH, or an
        injected path/script for tests). `prompt` is the audit instruction
        text delivered to `codex exec` via STDIN (not argv), to avoid
        Windows' ~32KB `CreateProcess` command-line limit ([WinError 206])
        on large prompts. `repo_root` (keyword-only, `str | Path | None`,
        default `None`) is the absolute tree codex should search from; if
        `None`, codex inherits the parent process's cwd (today's behavior).
    WOT-2026-046c -- barrera de privacidad (segunda salida del motor):
        `privacy_preflight` corre ANTES de construir el comando o abrir el
        `Popen`; un fallo al importar la barrera BLOQUEA tambien
        (fail-closed). `sensitivity` (keyword-only, default None) es la del
        caller: None cae al default DECLARADO de esta salida, `public`, y el
        CLI lo expone como `--data-sensitivity`.
    During: after `privacy_preflight` allows the original prompt, computes
        `prompt_envio = redact_payload_text(prompt)`, then builds
        `[codex_executable, *M4_ARGS, *extra_args, "-"]` (the
        `-` sentinel tells `codex exec` to read the prompt from stdin) and
        runs it via `subprocess.Popen` with `stdin=PIPE`, passing
        `cwd=repo_root` ONLY when `repo_root is not None` (an omitted
        `cwd=` preserves the exact inherited-cwd behavior of before this
        param existed), sending `prompt_envio` through
        `proc.communicate(input=prompt_envio, timeout=timeout)` and capturing
        stdout+stderr as text (UTF-8, replace-on-error). When `repo_root is
        None`, emits ONE warning to STDERR (never STDOUT) noting codex will
        see the inherited parent cwd. On timeout, kills the process tree
        and re-raises as `TimeoutError` with diagnostic context (no silent
        success is invented).
    After: on privacy-barrier refusal (or a barrier that cannot be loaded),
        raises `CodexAuditBlockedError` BEFORE any subprocess or network
        touch (WOT-2026-046c). On 0-byte stdout, raises
        `CodexAuditEmptyOutputError` (backend is dead
        per CEM), regardless of returncode. Otherwise returns a dict with
        `returncode`, `stdout`, `stdout_bytes`, `ok` (`returncode == 0`),
        `reason`, and `failure_mode` (`"quota"` when stderr carries the
        usage-limit banner, else `None`; always `None` when `ok`).
        WOT-2026-027g: the quota failure is NOT covered by the 0-bytes
        contract -- stdout stays non-empty and the banner travels on stderr,
        so without classifying by PATTERN it is indistinguishable from any
        other non-zero exit.
    """
    # WOT-2026-046c: la barrera de privacidad corre ANTES de tocar el
    # subprocess. Es la MISMA funcion que usa `send_to_profile` (no una copia
    # que pudiera desincronizarse); el lazy-import preserva el helper fino:
    # el modulo pesa (agents_config + sys.path) y solo se paga cuando hay
    # envio REAL. Sin barrera cargable no hay envio: fail-closed.
    try:
        from bus.payload_redaction import redact_payload_text
        from ensemble_dispatch import load_motor_config, privacy_preflight
    except Exception as exc:  # ImportError y cualquier fallo de su cadena
        raise CodexAuditBlockedError(
            f"privacy_preflight no cargable: {exc}; envio BLOQUEADO "
            "(fail-closed, WOT-2026-046c)"
        ) from exc
    backend_cfg: dict = {}
    private_roots: list[str] = []
    with contextlib.suppress(Exception):
        # Config legible => semantica fiel de trusted/private_roots.
        # Config NO legible => backend sin `trusted` (falla-cerrado por
        # `privacy_preflight`) y sin raices, NUNCA trusted:true inventado.
        motor_cfg = load_motor_config()
        backend_cfg = dict(motor_cfg.get("backends", {}).get("codex", {}) or {})
        private_roots = list(motor_cfg.get("ensemble_private_roots", []) or [])
    # El default `public` es el contrato DECLARADO de esta salida (bundles de
    # auditoria, la misma clase de material que los perfiles ensemble
    # clasifican public). La barrera sigue mordiendo por CONTENIDO
    # (credenciales, tokens opacos) y por RUTA (ensemble_private_roots).
    allowed, block_reason = privacy_preflight(
        prompt, sensitivity or "public", backend_cfg, private_roots
    )
    if not allowed:
        raise CodexAuditBlockedError(
            f"privacy_preflight BLOQUEA el envio via codex: {block_reason}"
        )
    prompt_envio = redact_payload_text(prompt)

    if repo_root is None:
        print(
            "WARNING: run_codex_audit: no repo_root given; codex will see "
            "the inherited parent cwd, not a declared search tree "
            "(WOT-2026-038l)",
            file=sys.stderr,
        )

    cmd = [codex_executable, *M4_ARGS, *(extra_args or []), "-"]
    popen_kwargs = {}
    if repo_root is not None:
        popen_kwargs["cwd"] = repo_root
    proc = subprocess.Popen(  # noqa: S603
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
        shell=False,
        encoding="utf-8",
        errors="replace",
        **popen_kwargs,
    )
    try:
        out, err = proc.communicate(input=prompt_envio, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc.pid)
        raise TimeoutError(
            f"codex exec timed out after {timeout}s; process tree killed "
            "(pipe-inheritance hang, see ensemble_dispatch.py 2026-07-16)"
        ) from None

    stdout = out or ""
    stdout_bytes = len(stdout.encode("utf-8", errors="replace"))

    if stdout_bytes == 0:
        raise CodexAuditEmptyOutputError(
            f"codex exec returned 0 bytes of stdout (returncode={proc.returncode}); "
            "0 bytes = backend dead (529), regardless of exit code. "
            f"stderr={err or ''!r}"
        )

    returncode = proc.returncode
    ok = returncode == 0
    # WOT-2026-027g: se clasifica SOLO en el camino de fallo. Un rc=0 nunca
    # lleva etiqueta, aunque el stderr contenga ruido que case el patron.
    failure_mode = None if ok else _detect_failure_mode(err or "")
    if ok:
        reason = "codex exec succeeded: non-empty stdout, returncode 0"
    elif failure_mode == "quota":
        reason = (
            f"codex exec sin cuota (usage limit) segun stderr, exit {returncode}; "
            "no es un fallo generico: reintentar mas tarde o rotar de backend"
        )
    else:
        reason = (
            f"codex exec returned non-zero exit ({returncode}) but produced "
            "non-empty stdout; content preserved, exit code is not the verdict"
        )
    return {
        "returncode": returncode,
        "stdout": stdout,
        "stdout_bytes": stdout_bytes,
        "ok": ok,
        "reason": reason,
        "failure_mode": failure_mode,
    }


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None:
        return args.prompt
    if args.prompt_file is not None:
        return Path(args.prompt_file).read_text(encoding="utf-8")
    if sys.stdin.isatty():
        raise SystemExit(
            "no prompt provided: use --prompt, --prompt-file, or pipe via stdin"
        )
    return sys.stdin.read()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run a Codex M4-recipe audit (codex exec --sandbox read-only "
            "--skip-git-repo-check -c service_tier=fast) and validate the "
            "result by CONTENT, not exit code."
        )
    )
    prompt_group = parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", help="Literal prompt text.")
    prompt_group.add_argument(
        "--prompt-file", help="Path to a file containing the prompt text."
    )
    parser.add_argument(
        "--codex-executable",
        default=DEFAULT_CODEX_EXECUTABLE,
        help=f"Codex executable to invoke (default: {DEFAULT_CODEX_EXECUTABLE}).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help=(
            "Absolute tree codex should search from (passed as cwd= to the "
            "Popen). If omitted, codex inherits the parent process's cwd "
            "and a warning is printed to stderr (WOT-2026-038l)."
        ),
    )
    parser.add_argument(
        "--data-sensitivity",
        choices=["public", "private", "secret"],
        default="public",
        help=(
            "Sensibilidad declarada del prompt ante privacy_preflight "
            "(WOT-2026-046c). Default public: mismo contrato declarado de "
            "esta salida para bundles de auditoria. private/secret abortan "
            "el envio salvo backend codex trusted:true (fail-closed)."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint.

    Before: argv holds an optional --prompt / --prompt-file / stdin source.
    During: reads the prompt, invokes `run_codex_audit`, prints a JSON
        result to stdout.
    After: exit 0 when stdout was non-empty (regardless of the wrapped
        codex process's own returncode, which is reported inside the JSON
        body per "exit code is not the verdict"); exit 2 when codex
        produced 0 bytes of stdout (backend dead, CodexAuditEmptyOutputError);
        exit 1 on any other invocation error (binary not found, timeout) and
        on a privacy block (`BLOCKED:` on stderr, WOT-2026-046c).
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        prompt = _read_prompt(args)
    except SystemExit as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        result = run_codex_audit(
            prompt,
            codex_executable=args.codex_executable,
            timeout=args.timeout,
            repo_root=args.repo_root,
            sensitivity=args.data_sensitivity,
        )
    except CodexAuditBlockedError as exc:
        # WOT-2026-046c: veto de privacidad, distinguible por PREFIJO. El rc
        # compartido con otros errores de invocacion se discute en
        # WOT-2026-046d, que es dueno del split BLOCKED-vs-crash.
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1
    except CodexAuditEmptyOutputError as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}, indent=2))
        return 2
    except (TimeoutError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0 if result["ok"] or result["stdout_bytes"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
