#!/usr/bin/env python3
"""WOT-2026-143a: integra un ticket en la rama del vuelo DESPUES de auditar su ultimo commit.

El bucle de lentes se exige por TICKET sobre su estado final (opcion B del usuario). Un
`git merge --ff-only` no dispara ningun hook previo (medido: `pre-merge-commit` no corre en
un ff y el `exit 1` de `post-merge` no lo bloquea), asi que ningun hook puede autorizar la
integracion. Este wrapper ES el camino: resuelve el tip del ticket con la MISMA funcion que
el escritor de objetivos del cierre, corre la MISMA `audit()` que `prepush_check`, y solo
si da OK hace el ff y deja un recibo. El paso de cierre `integration_receipts` exige ese
recibo por cada objetivo no declarado en `HISTORIC_LOOP_DEBT`.

Before: `--project-root` es el destino (donde viven scorecard, emitted_nonces y el
    contrato del ticket) y `--motor-root` el worktree del vuelo donde se integra (por
    defecto, el toplevel git del cwd). El script puede vivir en OTRO checkout que el que se
    integra (el clon candidato): los imports salen de ESE checkout, que ya trae
    `_ticket_tip_sha`; el worktree del vuelo no necesita tener este fichero. El arbol
    TRACKED del motor debe estar limpio (los ficheros no versionados no cuentan).
During: `_process_ticket_targets` (el del escritor, con `HEAD..candidato` como ventana) da
    la linea de objetivo; `_parse_loop_execution_targets` + `_loop_accreditation_failures`
    (las de prepush) la auditan. El tip debe ser el HEAD del candidato: un commit posterior
    sin auditar no se integra. La puerta de focales derivados deriva y ejecuta las pruebas
    implicadas sobre el arbol resultante, pide su turno compartido y vuelve a leer el motor
    antes de finalizar. Solo con OK corre `git merge --ff-only`. `--attest` no
    fusiona y no ejecuta la puerta `review_level`: audita un tip que YA esta
    integrado a mano (debe ser ancestro del HEAD).
After: rc 0 integrado (o atestado) y recibo escrito de forma atomica en
    `<project-root>/.agent/runtime/integration_receipts/<tip40>.json` (fuera del repo motor;
    el destino lo ignora por `.agent/runtime/*`); rc 1 audit/ff/linealidad en rojo, sin merge
    y sin recibo; rc 2 no verificable (project-root ausente, arbol tracked sucio, git
    ilegible), sin merge y sin recibo: fail-closed. rc 1 incluye focal en rojo; rc 2
    incluye turno no concedido o motor cambiado. Primera linea de stdout = contrato.

El recibo es OPERACIONAL, no criptografico: quien puede escribir `.agent/runtime/` puede
fabricarlo. La barrera es por AUSENCIA: saltarse el wrapper deja un objetivo sin recibo y el
cierre lo caza; no impide un `git merge` a mano, lo hace visible.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from scripts.flight.review_level import Classification


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))

from scripts.flight.suite_preflight import (  # noqa: E402, I001
    COST_BASE_ENV,
    COST_OUTPUT_ENV,
    NEW_TESTS_MAX_SECONDS,
    _diff_files,
    changed_tests,
    derive_and_run_ticket_focales,
    focal_gate_env,
    new_tests_cost,
    removed_tests_problem,
)
from scripts.flight.verify_user_authorization import (  # noqa: E402
    ticket_window_gitleaks_gate,
)

_RESULTANT_TREE_CHECKOUT_MAX_CHARS = 53
DERIVED_FOCALES_TIMEOUT_SECONDS = 3600
FOCAL_PROCESSES = 2
# Tope de ESPERA del turno, distinto del techo de EJECUCION.
DERIVED_FOCALES_TURN_WAIT_SECONDS = 3600

RECEIPT_SCHEMA = 1
RECEIPT_MODES = ("integrate", "attest", "cherry-pick")
RECEIPTS_REL = Path(".agent") / "runtime" / "integration_receipts"
_WRAPPER_AUTHORITY = "repo_motor"

# c-13: debt grandfathering is deliberately an exact, full-ID allowlist.
FROZEN_FAMILY_GRANDFATHER_IDS = (
    "WOT-2026-161j",
    "WOT-2026-161k",
    "WOT-2026-161l",
    "WOT-2026-161m",
    "WOT-2026-161n",
    "WOT-2026-161o",
    "WOT-2026-161q",
    "WOT-2026-161r",
    "WOT-2026-161s",
    "WOT-2026-161t",
)


class FamilyCheckError(ValueError):
    """Before: se recibe una ficha, canon o registro de familia declarativo.

    During: valida que el dato tenga la forma necesaria para medir c-13.
    After: el dato es interpretable o se lanza este error fail-closed.
    """


def receipt_path(project_root: Path, tip: str) -> Path:
    """Before: `tip` es un SHA40. During: compone la ruta. After: `<root>/<RECEIPTS_REL>/<tip>.json`."""
    return project_root / RECEIPTS_REL / f"{tip}.json"


def write_receipt(project_root: Path, receipt: dict) -> Path:
    """Before: `receipt` lleva `tip`. During: escribe en un temporal del MISMO directorio y
    lo renombra (un lector nunca ve un recibo a medias). After: la ruta escrita; `OSError`
    si el destino no es escribible (el llamante lo convierte en rc 2, sin recibo)."""
    path = receipt_path(project_root, receipt["tip"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(receipt, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, path)
    return path


def receipt_problem(project_root: Path, tip: str) -> str | None:
    """Before: `tip` es un SHA40 objetivo del cierre. During: lee su recibo. After: None si
    es valido (schema, tip, modo, `audit_ok` verdadero, `head_after` presente); si no, el
    motivo en una frase. Nunca lanza: un recibo ilegible es un motivo."""
    path = receipt_path(project_root, tip)
    if not path.is_file():
        return "sin recibo"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"recibo ilegible ({exc})"
    if not isinstance(data, dict):
        return "recibo no es un objeto JSON"
    if data.get("schema") != RECEIPT_SCHEMA or data.get("tip") != tip:
        return "recibo de otro schema o de otro tip"
    if data.get("mode") not in RECEIPT_MODES or data.get("audit_ok") is not True:
        return "recibo sin audit_ok verdadero o con modo desconocido"
    if not isinstance(data.get("head_after"), str) or not data["head_after"]:
        return "recibo sin head_after"
    if data.get("mode") == "cherry-pick":
        if not isinstance(data.get("audited_tip"), str) or not data["audited_tip"]:
            return "recibo cherry-pick sin audited_tip"
        if not isinstance(data.get("blobs"), dict):
            return "recibo cherry-pick sin blobs"
    return None


def receipts_with_call(project_root: Path, llamada: str) -> list[Path]:
    """Before: ``project_root`` names a destination and ``llamada`` is a call id.

    During: enumerate every JSON receipt and search its raw bytes for the call id,
        including truncated or otherwise invalid JSON receipts.
    After: return matching receipt paths in directory order; missing directories
        return an empty list and filesystem errors propagate as ``OSError``.
    """
    directory = project_root / RECEIPTS_REL
    needle = llamada.encode("ascii")
    matches: list[Path] = []
    try:
        entries = os.scandir(directory)
    except FileNotFoundError:
        return []
    with entries:
        for entry in entries:
            if entry.name.endswith(".json"):
                path = Path(entry.path)
                if needle in path.read_bytes():
                    matches.append(path)
    return matches


def valid_call_number(value: object) -> bool:
    """Before: ``value`` is a possible integration call number.

    During: check that it is exactly 32 lowercase hexadecimal characters.
    After: return ``True`` only for the canonical call-number format.
    """
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(char in "0123456789abcdef" for char in value)
    )


class _FocalesLines(list[str]):
    """Before: lines are focal-gate output and ``focales`` is its first tranche.

    During: retain normal list behavior while carrying the tranche separately.
    After: callers can distinguish an unavailable tranche (``None``) from an
        empty successful tranche (``[]``).
    """

    def __init__(self, lines: list[str], focales: list[str] | None = None):
        super().__init__(lines)
        self.focales = focales


def required_receipt_shas(targets_text: str) -> list[str]:
    """Before: `targets_text` es el fichero de objetivos. During: toma el primer token de cada
    linea (sin comentarios) salvo las de `delivery_authority=repo_destino` (el wrapper integra
    el motor; esas no pueden tener recibo). After: los SHA que exigen recibo, en orden y sin
    duplicados. Sin I/O."""
    shas: list[str] = []
    for raw in targets_text.splitlines():
        parts = raw.split("#", 1)[0].split()
        if not parts or "delivery_authority=repo_destino" in parts[1:]:
            continue
        if parts[0] not in shas:
            shas.append(parts[0])
    return shas


def _debt_ficha(sha: str) -> str | None:
    try:
        from scripts.check_loop_execution import historic_debt_ficha
    except ImportError:
        from check_loop_execution import historic_debt_ficha  # type: ignore[no-redef]
    return historic_debt_ficha(sha)


def _tip_in_head(motor_root: Path | None, tip: str) -> bool | None:
    """True/False si `tip` es/no ancestro del HEAD del motor; None si no se pudo comprobar."""
    if motor_root is None:
        return None
    try:
        rc = subprocess.run(  # noqa: S603
            ["git", "-C", str(motor_root), "merge-base", "--is-ancestor", tip, "HEAD"],  # noqa: S607
            capture_output=True,
            timeout=30,
            check=False,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(rc)


def verify_receipts(
    project_root: Path, targets_text: str, motor_root: Path | None
) -> tuple[list[str], list[str]]:
    """Before: `targets_text` es el fichero de objetivos que acaba de escribir el cierre.
    During: por cada SHA que exige recibo y NO esta en `HISTORIC_LOOP_DEBT`, valida su recibo
        (`receipt_problem`) y que el tip siga siendo ancestro del HEAD del motor.
    After: `(problemas, notas)`; `problemas` vacio = todo atestado. Las notas nombran la
        deuda exenta y la ancestria no comprobable (motor no resoluble); no son fallos."""
    problems: list[str] = []
    notes: list[str] = []
    for sha in required_receipt_shas(targets_text):
        ficha = _debt_ficha(sha)
        if ficha is not None:
            notes.append(f"{sha[:12]} exento: deuda historica {ficha}")
            continue
        problem = receipt_problem(project_root, sha)
        if problem is None and _tip_in_head(motor_root, sha) is False:
            problem = "el tip ya no es ancestro del HEAD del motor"
        if problem is None and motor_root is None:
            notes.append(f"{sha[:12]}: ancestria no comprobada (motor no resoluble)")
        if problem is not None:
            problems.append(f"{sha}: {problem}")
    return problems, notes


def _git(root: Path, *args: str) -> tuple[int, str]:
    from scripts.session_closeout import _git_stdout

    rc, out = _git_stdout(root, list(args))
    return rc, out.strip()


def _blob_sha(motor_root: Path, ref: str, path: str) -> str | None:
    """Before: `ref` y `path` identifican una entrada Git del motor.

    During: resuelve el blob con `git rev-parse`; una ruta ausente se representa
        como `None`, igual que una eliminacion en ambos extremos.
    After: devuelve el SHA del blob, `None` si la entrada no existe o si Git no
        pudo resolverla.
    """
    rc, blob = _git(motor_root, "rev-parse", "--verify", f"{ref}:{path}")
    return blob if rc == 0 and blob else None


def _changed_paths(motor_root: Path, base: str, tip: str) -> tuple[int, list[str], str]:
    """Before: `base` y `tip` son commits validos del motor.

    During: obtiene las rutas del diff de la ventana auditada.
    After: devuelve `(rc, rutas, salida)` y no modifica el repositorio.
    """
    rc, output = _git(motor_root, "diff", "--name-only", base, tip)
    return rc, output.splitlines() if rc == 0 else [], output


def _compare_blobs(
    motor_root: Path, head: str, tip: str, paths: list[str]
) -> tuple[list[str], dict[str, str | None]]:
    """Before: `head` es el resultado aplicado y `tip` el tip auditado.

    During: compara cada ruta modificada por ambos commits y conserva el blob
        esperado del tip, incluyendo `None` para borrados.
    After: devuelve `(rutas_distintas, blobs_del_tip)` sin escribir en Git.
    """
    mismatches: list[str] = []
    blobs: dict[str, str | None] = {}
    for path in paths:
        expected = _blob_sha(motor_root, tip, path)
        actual = _blob_sha(motor_root, head, path)
        blobs[path] = expected
        if expected != actual:
            mismatches.append(path)
    return mismatches, blobs


def audited_sha_for(
    project_root: Path, sha: str, motor_root: Path | None = None
) -> str:
    """Before: `sha` es el objetivo integrado y el destino contiene sus recibos.

    During: si hay un recibo cherry-pick valido, repite contra Git la prueba de
        blobs entre `audited_tip` y `sha`, devolviendo el tip auditado solo si
        todas las rutas y los blobs registrados siguen coincidiendo.
    After: devuelve el tip auditado en verde; ante cualquier ausencia, entrada
        invalida, ref ilegible o divergencia devuelve el propio `sha`.
    """
    path = receipt_path(project_root, sha)
    try:
        if receipt_problem(project_root, sha) is not None:
            return sha
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return sha
    if not isinstance(data, dict):
        return sha
    audited_tip = data.get("audited_tip")
    blobs = data.get("blobs")
    if (
        data.get("mode") != "cherry-pick"
        or not isinstance(audited_tip, str)
        or not audited_tip
        or not isinstance(blobs, dict)
    ):
        return sha
    root = motor_root or _cwd_toplevel()
    if _git(root, "rev-parse", "--verify", f"{sha}^{{commit}}")[0] != 0:
        return sha
    if _git(root, "rev-parse", "--verify", f"{audited_tip}^{{commit}}")[0] != 0:
        return sha
    for raw_path, expected in blobs.items():
        if not isinstance(raw_path, str) or not (
            expected is None or isinstance(expected, str)
        ):
            return sha
        audited_blob = _blob_sha(root, audited_tip, raw_path)
        integrated_blob = _blob_sha(root, sha, raw_path)
        if audited_blob != integrated_blob or audited_blob != expected:
            return sha
    return audited_tip


def _preflight(
    project_root: Path | None, motor_root: Path, attest: bool
) -> tuple[int, str] | None:
    """None si todo es verificable; si no, `(2, motivo)`. Solo mira ficheros TRACKED."""
    if project_root is None or not (project_root / ".agent").is_dir():
        return 2, f"project-root ausente o sin .agent/: {project_root}"
    if _git(motor_root, "rev-parse", "--git-dir")[0] != 0:
        return 2, f"motor-root no es un repo git: {motor_root}"
    if not attest:
        rc, dirty = _git(motor_root, "status", "--porcelain", "--untracked-files=no")
        if rc != 0 or dirty:
            return (
                2,
                f"arbol tracked del motor sucio o ilegible (rc={rc}): {dirty[:200]}",
            )
    return None


def _target_line(
    ticket: str, project_root: Path, motor_root: Path, since: str
) -> tuple[str | None, int, str]:
    """La linea de objetivo del ticket, resuelta por el escritor del cierre.

    Devuelve `(linea, rc, motivo)`: `rc` 0 con linea; 1 ticket sin objetivo auditable o sin
    tip lineal; 2 git no pudo comprobarlo."""
    from scripts import session_closeout as sc

    try:
        from scripts.prefix_resolver import (
            extract_prefix,
            resolve_prefix,
            resolve_prefix_known,
        )
    except ImportError:
        extract_prefix = resolve_prefix = resolve_prefix_known = None  # type: ignore[assignment]
    resolve_prefix = sc._known_prefix_adapter(
        resolve_prefix_known, resolve_prefix, project_root
    )
    res = sc._process_ticket_targets(
        ticket, project_root, motor_root, extract_prefix, resolve_prefix, [since]
    )
    if res.status == "SKIP":
        return None, 2, res.detail
    if res.status != "PASS" or len(res.lines) != 1:
        return None, 1, res.detail or f"{ticket}: ningun commit del rango lo entrega"
    return res.lines[0], 0, res.detail


def _audit_line(
    project_root: Path,
    line: str,
    motor_root: Path | None = None,
    veredictos: list[dict] | None = None,
) -> tuple[str, list[dict]]:
    """Audita UNA linea con las funciones de prepush y propaga el motor.

    Before: ``line`` es un target parseable y ``motor_root`` puede ser None.
    During: delega la auditoria y recoge todos los veredictos opcionalmente.
    After: devuelve ``(tip, fallos)`` manteniendo la firma consumida externamente.
    """
    from scripts import prepush_check as pp

    shas, dtype, loop, _src, _decl, phase, auth = pp._parse_loop_execution_targets(line)
    failures = pp._loop_accreditation_failures(
        project_root,
        shas,
        dtype,
        loop,
        phase,
        auth,
        motor_root,
        veredictos,
    )
    return shas[0], failures


def _append_equivalence_lines(lines: list[str], veredictos: list[dict]) -> list[str]:
    """Anade al final las equivalencias aun no impresas, sin duplicarlas.

    Before: ``lines`` es la salida de una rama posterior a la auditoria.
    During: agrega lineas canonicas que no aparecen ya en la salida.
    After: devuelve una lista nueva y deja ``lines`` intacta.
    """
    from scripts.check_loop_execution import equivalence_lines

    result = list(lines)
    existing = set(result)
    for verdict in veredictos:
        for line in equivalence_lines(
            verdict.get("commit_sha", ""), verdict.get("equivalentes", [])
        ):
            if line not in existing:
                result.append(line)
                existing.add(line)
    return result


def _family_equivalence_lines(commit_sha: str, records: list[dict]) -> list[str]:
    """Formatea la trazabilidad de equivalencias de las lentes de familia.

    Before: ``records`` son lentes contadas y pueden llevar ``equivalent_of``.
    During: genera una linea por origen y backend y elimina duplicados.
    After: devuelve lineas ordenadas sin tocar los registros.
    """
    result: list[str] = []
    for record in records:
        result.extend(
            f"EQUIVALENCIA {commit_sha} <- {source}: {record['backend_key']}"
            for source in record.get("equivalent_of", [])
        )
    return sorted(set(result))


def _run_review_level(  # noqa: C901
    ticket: str,
    base: str,
    tip: str,
    project_root: Path,
    motor_root: Path,
    prev_level: str | None = None,
    lower_reason: str | None = None,
) -> Classification:
    """Run the review classifier over the candidate integration window.

    Before: ``base`` and ``tip`` resolve in ``motor_root`` and the destination
        contains the live backlog and its optional archive.
    During: executes the canonical script as a subprocess and parses its output.
    After: returns a classification, converting malformed output to rc 2.
    """
    from scripts.flight.review_level import Classification

    if lower_reason is not None:
        if not lower_reason.strip():
            return Classification("completo", ("lower-reason-vacio",), 2)
        if prev_level is None:
            return Classification("completo", ("lower-reason-sin-prev-level",), 2)

    command = [
        sys.executable,
        "scripts/flight/review_level.py",
        "--base",
        base,
        "--sha",
        tip,
        "--backlog",
        str(project_root / ".agent" / "collaboration" / "backlog.md"),
        "--archive",
        str(project_root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"),
        "--ticket",
        ticket,
        "--repo",
        str(motor_root),
    ]
    if prev_level is not None:
        command.extend(["--prev-level", prev_level])
        if lower_reason is not None:
            command.extend(["--lower-reason", lower_reason])
    completed = subprocess.run(  # noqa: S603
        command,
        cwd=MOTOR_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    level = "completo"
    reasons: list[str] = []
    for line in completed.stdout.splitlines():
        if line.startswith("NIVEL="):
            level = line.partition("=")[2]
        elif line.startswith("RAZON="):
            reasons.append(line.partition("=")[2])
    if completed.returncode != 0 and not reasons:
        reasons.append("review-level-sin-razon")
    if level not in {"completo", "delta"}:
        return Classification("completo", ("review-level-ilegible",), 2)
    return Classification(level, tuple(reasons), completed.returncode)


def _finish(  # noqa: C901
    ticket: str,
    tip: str,
    mode: str,
    project_root: Path,
    motor_root: Path,
    base: str,
    classification: Classification | None = None,
    merge_base: str | None = None,
    prev_level: str | None = None,
    llamada: str | None = None,
    focales: list[str] | None = None,
) -> tuple[int, list[str]]:
    """Apply the review gate, then integrate and write the receipt.

    Before: ``classification`` is the result of the review-level subprocess for
        an integration, or ``None`` for attest mode. `merge_base` is required
        only by cherry-pick mode; ``llamada`` identifies this door call and
        ``focales`` records its first focal tranche.
    During: blocks fail-closed classifications before any Git mutation, rechecks
        the motor identity and commit identities, then applies either ff-only or
        the audited cherry-pick and atomically records the level, reasons and blob
        evidence. It removes any dead receipt immediately before an ff merge or
        before writing the cherry-pick receipt. Attest mode never checks identities.
    After: returns the wrapper contract without leaving a receipt on a block.
    """
    if mode in {"integrate", "cherry-pick"} and classification is not None:
        allowed, review_fields = review_level_gate(classification)
        if not allowed:
            reason = ", ".join(classification.reasons) or "revision-ilegible"
            print(reason, file=sys.stderr)
            return 2, [f"NO VERIFICABLE review_level {reason}"]
        review_fields["prev_level"] = prev_level
    else:
        review_fields = {}
    blob_paths: list[str] = []
    blobs: dict[str, str | None] = {}
    if mode == "cherry-pick":
        if merge_base is None:
            return 2, ["NO VERIFICABLE cherry-pick sin merge-base"]
        paths_rc, blob_paths, paths_output = _changed_paths(motor_root, merge_base, tip)
        if paths_rc != 0:
            return 2, [
                f"NO VERIFICABLE no se pudo listar la ventana {merge_base[:12]}..{tip[:12]}: "
                f"{paths_output[:200]}"
            ]
    if mode in {"integrate", "cherry-pick"}:
        head_change = _head_moved(motor_root, base)
        if head_change is not None:
            return 2, [head_change]
        identity = _identity_refusal(motor_root, merge_base or base, tip)
        if identity is not None:
            return identity
    if mode == "integrate":
        old_receipt = receipt_path(project_root, tip)
        try:
            old_receipt.unlink(missing_ok=True)
        except OSError as exc:
            return 2, [f"NO VERIFICABLE recibo anterior no borrado ({exc})"]
        rc, out = _git(motor_root, "merge", "--ff-only", tip)
        if rc != 0:
            head_change = _head_moved(motor_root, base)
            if head_change is not None:
                return 2, [head_change]
            return 1, [f"FAIL git merge --ff-only {tip[:12]} rc={rc}: {out[:200]}"]
    elif mode == "cherry-pick":
        rc, out = _git(motor_root, "cherry-pick", f"{merge_base}..{tip}")
        if rc != 0:
            abort_rc, abort_out = _git(motor_root, "cherry-pick", "--abort")
            abort_detail = ""
            if abort_rc != 0:
                abort_detail = f"; abort rc={abort_rc}: {abort_out[:160]}"
            return 1, [
                f"FAIL conflicto en git cherry-pick {merge_base[:12]}..{tip[:12]}"
                f"{abort_detail}"
            ]
    head_after = _git(motor_root, "rev-parse", "HEAD")[1]
    if mode == "integrate" and head_after != tip:
        return 1, [
            f"FAIL tras el ff el HEAD ({head_after[:12]}) no es el tip {tip[:12]}"
        ]
    if mode == "cherry-pick":
        count_rc, applied_count = _git(
            motor_root, "rev-list", "--count", f"{base}..{head_after}"
        )
        expected_rc, expected_count = _git(
            motor_root, "rev-list", "--count", f"{merge_base}..{tip}"
        )
        ancestor_rc = _git(motor_root, "merge-base", "--is-ancestor", base, head_after)[
            0
        ]
        if (
            ancestor_rc != 0
            or count_rc != 0
            or expected_rc != 0
            or applied_count != expected_count
        ):
            return 2, [
                "NO VERIFICABLE commits ajenos en M durante la integracion",
                f"base={base[:12]} head_after={head_after[:12]} "
                f"aplicados={applied_count or 'ilegible'} "
                f"esperados={expected_count or 'ilegible'}",
            ]
        mismatches, blobs = _compare_blobs(motor_root, head_after, tip, blob_paths)
        if mismatches:
            reset_rc, reset_out = _git(motor_root, "reset", "--hard", base)
            reset_detail = ""
            if reset_rc != 0:
                reset_detail = f"; reset rc={reset_rc}: {reset_out[:160]}"
            return 1, [
                "FAIL prueba de blobs distinta tras cherry-pick: "
                + ", ".join(mismatches)
                + reset_detail
            ]
    receipt_tip = head_after if mode == "cherry-pick" else tip
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "ticket": ticket,
        "tip": receipt_tip,
        "base_head": base,
        "head_after": head_after,
        "mode": mode,
        "merged": mode in {"integrate", "cherry-pick"},
        "audit_ok": True,
        "debt": _debt_ficha(tip),
        "ts": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "llamada": llamada,
        "focales": focales,
        **review_fields,
    }
    if mode == "cherry-pick":
        receipt.update(
            {
                "audited_tip": tip,
                "merge_base": merge_base,
                "blobs": blobs,
            }
        )
    try:
        if mode == "cherry-pick":
            old_receipt = receipt_path(project_root, head_after)
            old_receipt.unlink(missing_ok=True)
        path = write_receipt(project_root, receipt)
    except OSError as exc:
        return 2, [f"NO VERIFICABLE recibo no escrito ({exc}); el HEAD ya avanzo"]
    return 0, [f"OK {mode} {ticket} tip {receipt_tip[:12]} recibo {path}"]


def review_level_gate(classification: Classification) -> tuple[bool, dict[str, object]]:
    """Convert a review classification into an integration decision.

    Before: ``classification`` comes from the review-level CLI and has a stable
        level, reasons tuple, and return code.
    During: accepts only rc zero and prepares receipt fields; any other rc is a
        fail-closed block.
    After: returns ``(allowed, fields)`` without filesystem or Git side effects.
    """
    if classification.rc != 0:
        return False, {}
    return True, {
        "level": classification.level,
        "reasons": list(classification.reasons),
    }


PILARES_CANON_REL = Path(".agent/rules/common/vuelo_pilares.md")
_PILARES_VIEWS_FAILURE = (
    "FAIL vistas de pilares no frescas o ausentes. Ejecutar `python "
    "scripts/flight/check_pilares_views_fresh.py --generate` sobre el HEAD del "
    "motor no basta; rebasa el candidato sobre HEAD, regenera ahi las vistas, "
    "commitealas, repite el bucle de lentes sobre el nuevo tip y reintenta."
)


def check_pilares_views(
    tree: Path, canon_required: bool = False
) -> tuple[int, list[str]]:
    """Comprueba la frescura de las vistas del canon en el arbol juzgado.

    Before: ``tree`` es el checkout cuyo estado se va a integrar; ``canon_required``
        indica si el motor de origen tenia canon y por tanto exige encontrarlo.
    During: importa perezosamente el verificador y lo ejecuta sobre ``tree``.
        El generador que juzga es el del checkout desde el que corre el wrapper,
        no el de ``tree``.
    After: devuelve rc 0 si no hay canon opcional o si las vistas son frescas,
        rc 1 para ausencia o desfase exigible y rc 2 si no puede verificar.
    """
    canon_path = tree / PILARES_CANON_REL
    if not canon_path.exists():
        if canon_required:
            return 1, [_PILARES_VIEWS_FAILURE]
        return 0, []
    try:
        from scripts.flight.check_pilares_views_fresh import verify_views_fresh

        if not verify_views_fresh(project_root=tree):
            return 1, [_PILARES_VIEWS_FAILURE]
        return 0, []
    except Exception as exc:
        return 2, [f"NO VERIFICABLE error comprobando vistas de pilares: {exc}"]


def _resultant_tree_checkout(
    motor_root: Path, mode: str, head: str, cand: str, merge_base: str | None
) -> tuple[Path | None, list[str]]:
    """Build a short-path detached checkout of the tree integrate() would produce.

    Before: `mode` is ``"integrate"`` or ``"cherry-pick"``; `head`, `cand` and
        `merge_base` are the same SHAs `integrate()` already resolved.
        `motor_root` is only read (`git worktree add`), never mutated.
    During: creates a unique ``i428-`` temporary directory before checking its
        length, then ff checks out `cand` directly; cherry-pick checks out `head` and
        replays `merge_base..cand` INSIDE the temp checkout, never touching
        `motor_root`'s real HEAD (that happens later, in `_finish`, only if
        this gate and the ones before it pass). The checkout lives under a
        short root (<= 53 chars, WOT-2026-109d) and is never linked to the
        shared `.venv` junction: pytest runs via `sys.executable` from
        `_run_candidates`, so there is nothing to retire but the worktree
        itself (a `--force` remove that followed a `.venv` junction would
        delete the real, shared environment).
    After: returns `(path, [])` on success, or `(None, [reason, aviso?])` after
        removing the temporary tree on a long path, add failure, missing
        merge-base or cherry-pick preview conflict. A `reason` starting with
        ``FAIL`` is a conflict (the same class `_finish` would hit later),
        anything else is NO VERIFICABLE. The caller owns removing a successful
        worktree.
    """
    tmp_path = Path(tempfile.mkdtemp(prefix="i428-"))
    if len(str(tmp_path)) > _RESULTANT_TREE_CHECKOUT_MAX_CHARS:
        lines = [
            "NO VERIFICABLE ruta de checkout temporal excede "
            f"{_RESULTANT_TREE_CHECKOUT_MAX_CHARS} chars: {tmp_path}"
        ]
        return None, [*lines, *_remove_resultant_tree(motor_root, tmp_path)]
    checkout_ref = head if mode == "cherry-pick" else cand
    rc, out = _git(
        motor_root, "worktree", "add", "--detach", str(tmp_path), checkout_ref
    )
    if rc != 0:
        lines = [
            f"NO VERIFICABLE git worktree add del checkout temporal fallo: {out[:200]}"
        ]
        return None, [*lines, *_remove_resultant_tree(motor_root, tmp_path)]
    if mode == "cherry-pick":
        if merge_base is None:
            lines = [
                "NO VERIFICABLE cherry-pick sin merge-base para el checkout temporal"
            ]
            return None, [*lines, *_remove_resultant_tree(motor_root, tmp_path)]
        rc, out = _git(tmp_path, "cherry-pick", f"{merge_base}..{cand}")
        if rc != 0:
            _git(tmp_path, "cherry-pick", "--abort")
            lines = [
                "FAIL conflicto al previsualizar el cherry-pick en el checkout temporal: "
                f"{out[:200]}"
            ]
            return None, [*lines, *_remove_resultant_tree(motor_root, tmp_path)]
    return tmp_path, []


def _remove_resultant_tree(motor_root: Path, tmp_path: Path) -> list[str]:
    """Remove a resultant-tree worktree and report an unrecoverable residue.

    Before: ``tmp_path`` is the unique temporary checkout created for one
        integration attempt, and ``motor_root`` owns its Git worktree registry.
    During: asks Git to remove the worktree, removes any remaining directory,
        then prunes stale worktree metadata.
    After: returns one exact warning line only when the path still exists.
    """
    _git(motor_root, "worktree", "remove", "--force", str(tmp_path))
    if tmp_path.exists():
        shutil.rmtree(tmp_path, ignore_errors=True)
    _git(motor_root, "worktree", "prune")
    if tmp_path.exists():
        return [f"AVISO checkout temporal no retirado: {tmp_path}"]
    return []


def _turn_refusal(rc, result) -> str:
    """Convert a failed runner admission into the contract's exact cause.

    Before: ``rc`` and ``result`` are the raw values returned by
        ``run_pytest_safe.ensure_cross_worktree_slot``.
    During: classifies foreign holders, coordinator handoffs, the handoff mutex,
        and all remaining non-acquired responses without trusting ``rc`` alone.
    After: returns the Spanish ``NO VERIFICABLE`` cause for the focal gate.
    """
    holder = getattr(result, "holder", None)
    relevo_holder = getattr(result, "relevo_holder", None)
    if holder is not None:
        level = holder.level or "desconocido"
        return (
            f"NO VERIFICABLE turno de pytest no concedido en "
            f"{DERIVED_FOCALES_TURN_WAIT_SECONDS}s: titular pid={holder.pid} "
            f"arbol={holder.worktree} nivel={level}"
        )
    if relevo_holder is not None and relevo_holder.phase == "mutex":
        # El pid de este resultado es el nuestro, no el del titular del mutex.
        return (
            "NO VERIFICABLE turno de pytest no concedido: mutex de coordinacion ocupado"
        )
    if relevo_holder is not None:
        return (
            "NO VERIFICABLE turno de pytest no concedido: relevo de coordinadora "
            f"en curso (pid={relevo_holder.pid} fase={relevo_holder.phase})"
        )
    return f"NO VERIFICABLE turno de pytest no concedido: respuesta sin turno (rc={rc})"


@contextlib.contextmanager
def _pytest_turn(motor_root: Path, tmp_path: Path):
    """Acquire the shared pytest turn for the temporary resultant tree.

    Before: ``tmp_path`` is a Git worktree whose common coordination directory
        must be resolvable, and ``motor_root`` is the motor repository where
        admission telemetry belongs.
    During: points all six runner coordination globals at the temporary tree's
        shared paths, waits up to ``DERIVED_FOCALES_TURN_WAIT_SECONDS`` and
        yields ``None`` only when the runner reports ``acquired is True``.
    After: always releases first and restores the exact prior global objects;
        exceptions from admission or the guarded body propagate unchanged.
    """
    from scripts import run_pytest_safe as runner

    paths = runner.resolve_coordination_paths(tmp_path)
    fallback_common = (Path(tmp_path).resolve() / "agent-runtime").resolve()
    if paths.cross_worktree_lock.parent.resolve() == fallback_common:
        yield (
            "NO VERIFICABLE turno de pytest no pedido: carpeta comun de git no "
            f"resuelta para {tmp_path}"
        )
        return

    names = (
        "PROJECT_ROOT",
        "CROSS_WORKTREE_LOCK_FILE",
        "CROSS_WORKTREE_LOCK_DIR",
        "RELEVO_LOCK_FILE",
        "RELEVO_SUITE_MUTEX",
        "CROSS_WORKTREE_ADMISSION_JSONL",
    )
    previous = {name: getattr(runner, name) for name in names}
    try:
        runner.PROJECT_ROOT = Path(tmp_path)
        runner.CROSS_WORKTREE_LOCK_FILE = paths.cross_worktree_lock
        runner.CROSS_WORKTREE_LOCK_DIR = paths.cross_worktree_lock.parent
        runner.RELEVO_LOCK_FILE = paths.relevo_lock
        runner.RELEVO_SUITE_MUTEX = paths.relevo_suite_mutex
        runner.CROSS_WORKTREE_ADMISSION_JSONL = (
            Path(motor_root)
            / ".agent"
            / "runtime"
            / "pytest-safe"
            / "cross_worktree_admission.jsonl"
        )
        rc, result = runner.ensure_cross_worktree_slot(
            force_parallel=False,
            wait_lock=DERIVED_FOCALES_TURN_WAIT_SECONDS,
            level="unit",
        )
        yield None if result.acquired is True else _turn_refusal(rc, result)
    finally:
        try:
            runner.release_cross_worktree_lock()
        finally:
            for name, value in previous.items():
                setattr(runner, name, value)


def _soltadas_problem(
    tree: Path, soltadas: list[str], primera: list[str]
) -> str | None:
    """Check that every released file is covered by the first focal tranche.

    Before: ``soltadas`` names files the preceding test tranche released and
        ``primera`` is the first-part list, whether predicted or actually run.
    During: expands file candidates to node ids and compares them with the
        candidates actually present in the first tranche; a nonexistent file
        is also treated as missing.
    After: returns the exact failure line naming every uncovered release, or
        ``None`` when every released file is covered.
    """
    from scripts.flight.suite_preflight import _nodeids_for_file

    corridas = set(primera)
    faltan = [
        path
        for path in soltadas
        if path not in corridas and not set(_nodeids_for_file(tree, path)) <= corridas
    ]
    if not faltan:
        return None
    return "FAIL la tanda solto pruebas que la puerta no corre: " + ", ".join(faltan)


def _ticket_window_focales_gate(  # noqa: C901
    motor_root: Path,
    mode: str,
    head: str,
    cand: str,
    merge_base: str | None,
    soltadas: list[str] | None = None,
) -> tuple[int, list[str]]:
    """Derive and report both focal tranches on the RESULTANT tree (WOT-2026-428a).

    Before: called only inside `integrate()`'s `if not attest:` branch, after
        gitleaks and before `_finish`; `head`/`cand`/`merge_base` are the same
        values `integrate()` already resolved. Covers K-233 (a changed
        `agents.json` derives its textual consumers) and K-234 (a changed
        producer/importer derives its tests) in one mechanism.
    During: derives changed/deleted paths for the ticket window with
        `suite_preflight._diff_files` and builds a short-path detached
        checkout of the tree the merge/cherry-pick WOULD produce (never
        `motor_root`'s live HEAD); checks pillar-view freshness there and then
        runs `derive_and_run_ticket_focales` there, including its bounded second
        tranche for tests that consume changed paths, with project and pytest
        selection variables stripped from the subprocess environment and the
        resultant tree's ``.agent`` first on ``PYTHONPATH``,
        requesting ``FOCAL_PROCESSES`` whole files concurrently in each tranche,
        acquiring the shared pytest turn with a separate 3600-second wait
        ceiling. All output inside the gate goes to stderr. With ``soltadas``,
        requires each of those files to be wholly in the first tranche, both
        before asking for the turn and against the list that ran.
    After: rc 0 ("0 focales derivados" or all green) and ``focales`` records
        only the first tranche; rc 1 FAIL naming the red
        candidate, the cherry-pick preview conflict, or stale/missing pillar
        views (or a missing canon) in the resultant tree, without running
        focales, or a released file that the first tranche does not run; rc 2
        NO VERIFICABLE for an error checking those views, an
        illegible mandatory source, a timeout/command_too_long execution, a
        turn refusal or a checkout failure, no merge/recibo. The temp worktree
        is always removed; unreadable test modules and cost reports add warnings
        and do not abort the focal run, while an unreadable commit log skips the
        removal and expensive-test judgements; the two focal-warning forms are
        added after the primary contract line, and a removal failure adds an
        exact warning line.
    """
    focales: list[str] | None = None
    base_for_diff = merge_base if mode == "cherry-pick" else head
    changed = _diff_files(motor_root, base_for_diff, cand)
    deleted = _diff_files(motor_root, base_for_diff, cand, diff_filter="D")
    tmp_path, checkout_lines = _resultant_tree_checkout(
        motor_root, mode, head, cand, merge_base
    )
    if tmp_path is None:
        rc = 1 if checkout_lines and checkout_lines[0].startswith("FAIL") else 2
        return rc, checkout_lines
    result_rc = 2
    result_lines: list[str] = []
    cost_output = None
    cost_warnings: list[str] = []
    try:
        views_rc, views_lines = check_pilares_views(
            tmp_path, canon_required=(motor_root / PILARES_CANON_REL).exists()
        )
        if views_rc != 0:
            result_rc = views_rc
            result_lines = [*views_lines]
            # El finally anade avisos de retirada a esta misma lista devuelta.
            return result_rc, result_lines
        if soltadas:
            from scripts.flight.suite_preflight import derive_ticket_focales

            with contextlib.redirect_stdout(sys.stderr):
                previa = derive_ticket_focales(tmp_path, changed, deleted)
            if previa["status"] != "unverifiable":
                problem = _soltadas_problem(tmp_path, soltadas, previa["candidates"])
                if problem:
                    result_rc, result_lines = 1, [problem]
                    return result_rc, result_lines
        # The window sits on HEAD, also in a cherry-pick: compare with HEAD.
        try:
            new_tests, removed_tests = changed_tests(tmp_path, head)
        except (
            OSError,
            RuntimeError,
            SyntaxError,
            ValueError,
            subprocess.SubprocessError,
        ) as exc:
            # An unreadable test module is a red of the focal run, not of this.
            new_tests, removed_tests = set(), set()
            cost_warnings = [f"AVISO coste de las pruebas nuevas no medible: {exc!r}"]
        log_rc, message = _git(
            motor_root, "log", "--format=%B", f"{base_for_diff}..{cand}"
        )
        if log_rc != 0:
            removed_tests = set()
            cost_warnings.append(
                "AVISO mensajes de la entrega ilegibles: no se juzga lo que quita ni lo que cuesta"
            )
        problem = removed_tests_problem(removed_tests, message)
        if problem:
            result_rc, result_lines = 1, [problem]
            return result_rc, result_lines
        env = focal_gate_env(tmp_path)
        for inherited in ("COLA_PYTEST_PASE", COST_BASE_ENV, COST_OUTPUT_ENV):
            env.pop(inherited, None)
        cost_output = tempfile.TemporaryDirectory(
            prefix="coste-", ignore_cleanup_errors=True
        )
        if new_tests and (tmp_path / "scripts/flight/suite_preflight.py").is_file():
            env.update({COST_BASE_ENV: head, COST_OUTPUT_ENV: cost_output.name})
        with contextlib.redirect_stdout(sys.stderr):
            result = derive_and_run_ticket_focales(
                tmp_path,
                changed,
                deleted,
                budget_seconds=DERIVED_FOCALES_TIMEOUT_SECONDS,
                env=env,
                turn=lambda: _pytest_turn(motor_root, tmp_path),
                processes=FOCAL_PROCESSES,
            )
        status = result["status"]
        candidates = result.get("candidates", [])
        second_candidates = result.get("second_candidates", [])
        unfinished_files = result.get("unfinished_files", [])
        all_candidates = [*candidates, *second_candidates]
        focales_text = ", ".join(all_candidates) if all_candidates else "(ninguno)"
        uncovered = (
            result.get("sources", {}).get("path_consumers", {}).get("uncovered", [])
        )

        not_run = list(unfinished_files)
        if status == "timeout" and not unfinished_files:
            not_run.extend(
                result.get("sources", {}).get("path_consumers", {}).get("second", [])
            )
        warnings = []
        if not_run:
            warnings.append(
                f"AVISO focales sin correr ({len(not_run)}): " + ", ".join(not_run)
            )
        warnings.extend(f"AVISO sin prueba que lo lea: {path}" for path in uncovered)

        if status == "unverifiable":
            result_rc, result_lines = (
                2,
                [f"NO VERIFICABLE fuente obligatoria ilegible: {result['cause']}"],
            )
        elif status == "no_turn":
            result_rc, result_lines = (
                2,
                [
                    result["cause"],
                    f"Focales derivados ({len(all_candidates)}): {focales_text}",
                ],
            )
        elif status == "empty":
            focales = []
            result_rc, result_lines = 0, ["OK 0 focales derivados"]
        elif status == "green" and not not_run:
            focales = list(candidates)
            result_rc, result_lines = (
                0,
                [
                    f"OK {len(all_candidates)} focal(es) derivados en verde: "
                    f"{focales_text}"
                ],
            )
        elif status == "red":
            culprit = result["execution"]["first_red"]
            result_rc, result_lines = (
                1,
                [
                    f"FAIL focal derivado en rojo: {culprit}",
                    f"Focales derivados ({len(all_candidates)}): {focales_text}",
                ],
            )
        elif status == "timeout":
            unfinished = result["execution"].get("unfinished_candidates", candidates)
            unfinished_text = ", ".join(unfinished) if unfinished else "(ninguno)"
            result_rc, result_lines = (
                2,
                [
                    "NO VERIFICABLE ejecucion de focales derivados: timeout "
                    f"({DERIVED_FOCALES_TIMEOUT_SECONDS}s)",
                    f"Focales derivados ({len(all_candidates)}): {focales_text}",
                    f"Focales sin terminar: {unfinished_text}",
                ],
            )
        else:
            result_rc, result_lines = (
                2,
                [
                    f"NO VERIFICABLE ejecucion de focales derivados: {result['execution']}"
                ],
            )
        if soltadas and result_rc == 0:
            problem = _soltadas_problem(tmp_path, soltadas, candidates)
            if problem:
                result_rc, result_lines = 1, [problem]
        if new_tests and result_rc == 0:
            measured: dict[str, list[float]] = {}
            for path in Path(cost_output.name).glob("*.json"):
                try:
                    for nodeid, cost in json.loads(path.read_text("utf-8")).items():
                        # A file repeated alone counts once, at its lower cost.
                        measured[nodeid] = min(cost, measured.get(nodeid, cost))
                except (OSError, ValueError) as exc:  # noqa: PERF203
                    cost_warnings.append(f"AVISO informe de coste ilegible: {exc!r}")
            line, needs_reason = new_tests_cost(new_tests, measured, message)
            warnings.append(line)
            if needs_reason and log_rc == 0:
                result_rc = 1
                result_lines = [
                    f"FAIL las pruebas nuevas pasan de {NEW_TESTS_MAX_SECONDS} s: "
                    "junta varias, comparte el repositorio o pon en el mensaje "
                    "una linea «Pruebas-coste: <motivo>»"
                ]
        warnings.extend(cost_warnings)
        if status != "unverifiable":
            result_lines.extend(warnings)
    finally:
        if cost_output is not None:
            cost_output.cleanup()
        removal_lines = _remove_resultant_tree(motor_root, tmp_path)
        if removal_lines:
            if result_lines:
                result_lines.extend(removal_lines)
            else:
                print(removal_lines[-1], file=sys.stderr)
    return result_rc, _FocalesLines(result_lines, focales if result_rc == 0 else None)


def _motor_changed_during_gate(
    project_root: Path, motor_root: Path, head: str
) -> str | None:
    """Verify that the motor stayed at the evaluated clean state.

    Before: ``head`` is the motor HEAD captured before the focal gate, and
        ``project_root``/``motor_root`` are the same roots used by integration.
    During: reads HEAD again and re-runs the normal non-attest preflight.
    After: returns an exact ``NO VERIFICABLE`` reason when HEAD or cleanliness
        changed, otherwise ``None``.
    """
    moved = _head_moved(motor_root, head)
    if moved is not None:
        return moved
    bad = _preflight(project_root, motor_root, False)
    if bad is not None:
        return (
            "NO VERIFICABLE el arbol del motor cambio durante la puerta de focales: "
            f"{bad[1]}"
        )
    return None


def _head_moved(motor_root: Path, head: str) -> str | None:
    """Before: ``head`` es el HEAD evaluado del motor.

    During: relee exclusivamente ``HEAD`` sin modificar el checkout.
    After: devuelve los mismos textos de la barrera de focales si el HEAD es
        ilegible o distinto, o ``None`` cuando sigue siendo el evaluado.
    """
    rc, now = _git(motor_root, "rev-parse", "HEAD")
    if rc != 0 or not now:
        return (
            "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: "
            f"evaluado {head[:12]}, actual ilegible"
        )
    if now != head:
        return (
            "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: "
            f"evaluado {head[:12]}, actual {now[:12]}"
        )
    return None


def _queue_refusal(motor_root: Path, ticket: str, commit: str) -> str | None:
    """Before: la puerta resolvio ticket y commit candidatos.

    During: consulta la cola desde una importacion local para evitar un ciclo de
        importacion entre la puerta y su corredor.
    After: devuelve el rechazo fail-closed o ``None`` si el pase es valido.
    """
    from scripts.flight.cola_pytest import rechazo_de_cola

    return rechazo_de_cola(
        motor_root, ticket, commit, os.environ.get("COLA_PYTEST_PASE")
    )


def _candidate_citations_gate(
    project_root: Path,
    motor_root: Path,
    mode: str,
    head: str,
    cand: str,
    merge_base: str | None,
) -> tuple[int, list[str]]:
    """Comprueba citas contra el arbol que produciria la integracion.

    Before: ``project_root`` es el destino git, ``motor_root`` el motor y los
        refs describen la misma integracion que ejecutara ``_finish``.
    During: prepara el plan sin temporales, crea el checkout resultante solo si
        hace falta, juzga sus citas y lo retira siempre.
    After: devuelve el veredicto de citas y conserva avisos de retirada al
        final; una excepcion del juicio se propaga tras limpiar el checkout.
    """
    from scripts import check_backlog_admission as cba
    from scripts.flight import candidate_citations

    try:
        plan = candidate_citations.prepare(project_root, motor_root, cand)
    except (candidate_citations.NotVerifiable, cba.MeasurementError) as exc:
        return 2, [f"NO VERIFICABLE citas: {exc}"]
    if not plan.needs_tree:
        return 0, []
    result_tree, tree_lines = _resultant_tree_checkout(
        motor_root, mode, head, cand, merge_base
    )
    if result_tree is None:
        rc = 1 if tree_lines and tree_lines[0].startswith("FAIL") else 2
        return rc, tree_lines
    result: tuple[int, list[str]] | None = None
    try:
        result = candidate_citations.judge(plan, motor_root, result_tree)
    finally:
        removal_lines = _remove_resultant_tree(motor_root, result_tree)
        if result is None:
            if removal_lines:
                print(removal_lines[-1], file=sys.stderr)
        else:
            result = (result[0], [*result[1], *removal_lines])
    if result is None:
        raise RuntimeError("el juicio de citas no devolvio resultado")
    return result


def _identity_refusal(
    motor_root: Path, base: str, tip: str
) -> tuple[int, list[str]] | None:
    """Refuse a window or motor config with an identity that is not ours.

    Before: ``motor_root`` is the motor and ``base..tip`` is the integration window.
    During: imports the identity checks lazily to preserve the receipt writer's
        source-line contract and evaluates local config before commit identities.
    After: returns a fail-closed refusal, or ``None`` when both checks pass.
    """
    from scripts.check_commit_worktree import check_local_identity, foreign_identities

    code, message = check_local_identity(motor_root)
    if code != 0:
        return code, [
            f"{'FAIL' if code == 1 else 'NO VERIFICABLE'} identidad de git del motor",
            *message.splitlines(),
        ]
    wrong = foreign_identities(motor_root, base, tip)
    if wrong is None:
        return 2, ["NO VERIFICABLE identidad de los commits de la ventana"]
    if wrong:
        return 1, [
            "FAIL commits con una identidad que no es la del repositorio",
            *(f"  {line}" for line in wrong),
        ]
    return None


def check_unblock_trace_gate(
    ticket: str, motor_root: Path, revision_range: str
) -> tuple[int, list[str]]:
    """Audita la traza de desbloqueo de la ventana que se va a integrar.

    Before: `revision_range` es la ventana ya calculada por `integrate` y no se
        recalcula.
    During: localiza el script desde `check_unblock_trace.__file__`, es decir,
        desde el checkout del wrapper y no desde `motor_root`, que puede no
        tenerlo; el respaldo `import check_unblock_trace` se conserva porque
        tambien es lo que ve `check_guard_wiring` como cableado.
    After: rc 0 no devuelve lineas; rc 1 solo es un hallazgo si existe una
        linea `FAIL: <sha40>: `; todo lo demas (import, ejecucion, traceback,
        error operativo u otro rc) devuelve rc 2.
    """
    import re  # aqui y no arriba: producer_registry.yaml cita la linea 115

    prefix = f"NO VERIFICABLE unblock-trace {ticket}: "
    try:
        try:
            from scripts import check_unblock_trace
        except ImportError:
            import check_unblock_trace  # type: ignore[no-redef]
        script = Path(check_unblock_trace.__file__).resolve()
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(script),
                "--motor-root",
                str(motor_root),
                "--range",
                revision_range,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except Exception as exc:
        return 2, [f"{prefix}{exc!r}"]
    if result.returncode == 0:
        return 0, []
    output = [
        line
        for line in (result.stdout + "\n" + result.stderr).splitlines()
        if line.strip()
    ]
    findings = [line for line in output if re.match(r"FAIL: [0-9a-f]{40}: ", line)]
    if result.returncode != 1 or not findings:
        return 2, [f"{prefix}el verificador salio con rc {result.returncode}", *output]
    return 1, [
        f"FAIL unblock-trace {ticket}: {len(findings)} finding(s) en {revision_range}",
        *output,
        f'reproducir: "{Path(sys.executable).as_posix()}" "{script.as_posix()}" '
        f'--motor-root "{Path(motor_root).resolve().as_posix()}" '
        f"--range {revision_range}",
        '(en PowerShell antepon "& " al comando)',
        "revalidar: corregir el mensaje del commit con "
        f"PREEXISTING_GATE_UNBLOCK: {ticket} (desbloqueo declarativo) o "
        f"NOT_PREEXISTING_UNBLOCK: {ticket} (candidato no declarativo del propio "
        "ticket); al enmendar cambia el SHA: acreditar el bucle para el tip nuevo y "
        "volver a ejecutar integrate_ticket, que recalcula la ventana",
    ]


def integrate(  # noqa: C901
    ticket: str,
    candidate: str,
    project_root: Path | None,
    motor_root: Path,
    attest: bool = False,
    cherry_pick: bool = False,
    prev_level: str | None = None,
    lower_reason: str | None = None,
    soltadas: list[str] | None = None,
    llamada: str | None = None,
) -> tuple[int, list[str]]:
    """Audita el ultimo commit de `ticket` y, solo con OK, lo integra y deja el recibo.

    Before: ver el docstring del modulo. `candidate` es un ref/SHA que resuelve en `motor_root`.
    During: preflight -> identidad local y de la ventana -> linea de objetivo
        (ventana `HEAD..candidato`, la ventana `merge-base..candidato` en
        cherry-pick, o la historia del candidato en `--attest`) -> tip == candidato
        -> audit -> traza de desbloqueo -> citas -> vistas -> focales -> aplicacion.
        `--attest` no mira la traza de desbloqueo.
        En `--attest`, las citas solo anaden avisos y no bloquean; ``soltadas``
        son ficheros que la tanda no corrio y que tienen que ir enteros en la
        primera parte de la puerta. ``llamada`` se valida contra recibos previos
        y el recibo final conserva ``focales``.
    After: `(rc, lineas)`; la primera linea es el contrato. rc 0/1/2 como el modulo.
    """
    if cherry_pick and attest:
        return 2, ["NO VERIFICABLE --cherry-pick es excluyente con --attest"]
    if not attest and lower_reason is not None:
        if not lower_reason.strip():
            return 2, ["NO VERIFICABLE lower-reason-vacio"]
        if prev_level is None:
            return 2, ["NO VERIFICABLE lower-reason-sin-prev-level"]
    bad = _preflight(project_root, motor_root, attest)
    if bad is not None or project_root is None:
        return 2, [f"NO VERIFICABLE {bad[1] if bad else 'project-root ausente'}"]
    if llamada is not None and not valid_call_number(llamada):
        return 2, ["NO VERIFICABLE --llamada mal formada"]
    if llamada is not None:
        try:
            if receipts_with_call(project_root, llamada):
                return 2, ["NO VERIFICABLE --llamada ya usada o no comprobable"]
        except OSError:
            return 2, ["NO VERIFICABLE --llamada ya usada o no comprobable"]
    rc, cand = _git(motor_root, "rev-parse", "--verify", f"{candidate}^{{commit}}")
    rc_h, head = _git(motor_root, "rev-parse", "HEAD")
    if rc != 0 or rc_h != 0:
        return 2, [f"NO VERIFICABLE el candidato {candidate!r} o HEAD no resuelven"]
    if not attest:
        refusal = _queue_refusal(motor_root, ticket, cand)
        if refusal is not None:
            return 2, [refusal]
    merge_base: str | None = None
    if cherry_pick:
        rc_mb, merge_base = _git(motor_root, "merge-base", head, cand)
        if rc_mb != 0 or not merge_base:
            return 2, [
                f"NO VERIFICABLE no hay merge-base entre HEAD {head[:12]} y candidato {cand[:12]}"
            ]
        since = f"{merge_base}..{cand}"
    else:
        anc = (
            ("merge-base", "--is-ancestor", cand, head)
            if attest
            else ("merge-base", "--is-ancestor", head, cand)
        )
        if _git(motor_root, *anc)[0] != 0:
            sentido = (
                "no es ancestro del HEAD" if attest else "no es un ff sobre el HEAD"
            )
            return 1, [f"FAIL el candidato {cand[:12]} {sentido} {head[:12]}"]
        since = cand if attest else f"{head}..{cand}"
    if not attest:
        identity = _identity_refusal(motor_root, merge_base or head, cand)
        if identity is not None:
            return identity
    line, rc_t, why = _target_line(ticket, project_root, motor_root, since)
    if line is None:
        return rc_t, [f"{'NO VERIFICABLE' if rc_t == 2 else 'FAIL'} {why}"]
    if f"delivery_authority={_WRAPPER_AUTHORITY}" not in line.split():
        return 1, [f"FAIL {ticket} no declara delivery_authority={_WRAPPER_AUTHORITY}"]
    veredictos: list[dict] = []
    tip, failures = _audit_line(project_root, line, motor_root, veredictos)
    if tip != cand:
        return 1, _append_equivalence_lines(
            [
                f"FAIL el tip {tip[:12]} no es el candidato {cand[:12]}: hay commits sin auditar"
            ],
            veredictos,
        )
    if failures:
        detail = [
            f"  {v['commit_sha']}: {len(v['distinct_backends'])}/{v['min_distinct']}"
            for v in failures
        ]
        return 1, _append_equivalence_lines(
            [f"FAIL audit del bucle en rojo para {ticket}", *detail], veredictos
        )
    family_lines: list[str] = []
    if not attest:
        unblock_rc, unblock_lines = check_unblock_trace_gate(ticket, motor_root, since)
        if unblock_rc != 0:
            return unblock_rc, _append_equivalence_lines(unblock_lines, veredictos)
        family_rc, family_lines = check_family(
            ticket,
            tip,
            project_root,
            motor_root,
            any(v.get("equivalentes") for v in veredictos),
        )
        if family_rc != 0:
            return family_rc, _append_equivalence_lines(family_lines, veredictos)
    classification = None
    mode = "cherry-pick" if cherry_pick else "integrate"
    citation_lines: list[str] = []
    focales_lines: list[str] = []
    if not attest:
        review_base = merge_base if cherry_pick else head
        classification = _run_review_level(
            ticket,
            review_base,
            tip,
            project_root,
            motor_root,
            prev_level,
            lower_reason,
        )
        gitleaks_decision = ticket_window_gitleaks_gate(motor_root, since)
        if gitleaks_decision.reason == "gitleaks-findings":
            detail = gitleaks_decision.detail or "sin detalle reproducible"
            return 1, _append_equivalence_lines(
                [
                    "FAIL hallazgo de gitleaks en la ventana del ticket",
                    f"  {detail}",
                ],
                veredictos,
            )
        if not (
            gitleaks_decision.allowed and gitleaks_decision.reason == "gitleaks-clean"
        ):
            detail = gitleaks_decision.detail or "sin detalle reproducible"
            return 2, _append_equivalence_lines(
                [
                    f"NO VERIFICABLE gate de gitleaks ({gitleaks_decision.reason})",
                    f"  {detail}",
                ],
                veredictos,
            )
        citation_rc, citation_lines = _candidate_citations_gate(
            project_root, motor_root, mode, head, tip, merge_base
        )
        if citation_rc != 0:
            return citation_rc, _append_equivalence_lines(citation_lines, veredictos)
        focales_rc, focales_lines = _ticket_window_focales_gate(
            motor_root, mode, head, tip, merge_base, *([soltadas] if soltadas else [])
        )
        if focales_rc != 0:
            return focales_rc, _append_equivalence_lines(
                [*focales_lines, *citation_lines], veredictos
            )
        motor_change = _motor_changed_during_gate(project_root, motor_root, head)
        if motor_change is not None:
            return 2, _append_equivalence_lines(
                [motor_change, *citation_lines], veredictos
            )
        queue_refusal = _queue_refusal(motor_root, ticket, cand)
        if queue_refusal is not None:
            return 2, _append_equivalence_lines(
                [queue_refusal, *citation_lines], veredictos
            )
    else:
        from scripts.flight import candidate_citations

        try:
            citation_lines = candidate_citations.attest_warnings(
                project_root, motor_root
            )
        except Exception as exc:
            citation_lines = [f"AVISO citas no medibles: {exc!r}"]
    finish_rc, finish_lines = _finish(
        ticket,
        tip,
        "attest" if attest else mode,
        project_root,
        motor_root,
        head,
        classification,
        merge_base if cherry_pick else None,
        prev_level,
        llamada,
        getattr(focales_lines, "focales", None) if not attest else None,
    )
    return finish_rc, _append_equivalence_lines(
        [*finish_lines, *family_lines, *citation_lines, *focales_lines], veredictos
    )


def parse_ficha_models(text: str) -> dict[str, tuple[str, str]]:
    """Extrae autor y revisor desde las claves planas de una ficha.

    Before: `text` contiene una ficha con `autor_modelo:` y
        `revisor_modelo:` en formato `backend|model`.
    During: recorre la ficha ENTERA linea a linea (la clave se lee en cualquier
        seccion, tipicamente la 1 Metadatos); rechaza valor vacio, partes
        adicionales y clave REPETIDA.
    After: devuelve `{"autor": (backend, model), "revisor": (...)}` o lanza
        `FamilyCheckError` nombrando la clave defectuosa.
    """
    found: dict[str, tuple[str, str]] = {}
    keys = {"autor_modelo": "autor", "revisor_modelo": "revisor"}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        normalized_key = key.strip().casefold()
        if normalized_key not in keys:
            continue
        parts = [part.strip() for part in value.split("|")]
        if not separator or len(parts) != 2 or any(not part for part in parts):
            raise FamilyCheckError(f"clave {normalized_key} mal formada")
        result_key = keys[normalized_key]
        if result_key in found:
            raise FamilyCheckError(f"clave {normalized_key} repetida")
        found[result_key] = (parts[0], parts[1])
    for raw_key, result_key in keys.items():
        if result_key not in found:
            raise FamilyCheckError(f"falta la clave {raw_key}")
    return found


def canon_p33_status(text: str) -> str | None:
    """Obtiene el estado de la fila P33 del canon de pilares.

    Before: `text` es el Markdown del canon que puede contener una tabla P33.
    During: divide cada fila en celdas y acepta solo la fila cuya primera celda
        es exactamente `P33`.
    After: devuelve la tercera celda limpia o `None` si la fila no existe.
    """
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if cells and cells[0] == "":
            cells = cells[1:]
        if cells and cells[-1] == "":
            cells = cells[:-1]
        if len(cells) >= 3 and cells[0] == "P33":
            return cells[2]
    return None


def family_violations(
    author_family: str,
    reviewer_family: str,
    lenses: list[dict],
    author_model: str | None = None,
    reviewer_model: str | None = None,
) -> list[str]:
    """Nombra cada lente contada que comparte modelo o familia con un papel.

    Before: `author_family` y `reviewer_family` son familias resueltas y cada
        lente tiene backend, model, backend_key y family.
    During: compara por modelo cuando el papel declara modelo y conserva la
        comprobacion historica por familia cuando no lo declara.
    After: devuelve las lineas de fallo en orden de entrada; no tiene I/O.
    """
    from scripts.flight.resolver_asignacion import linea_modelo, relacion_modelos

    violations: list[str] = []
    for lens in lenses:
        for role, family, model in (
            ("autor", author_family, author_model),
            ("revisor", reviewer_family, reviewer_model),
        ):
            if model is None:
                same = lens["family"] == family
            else:
                same = (
                    relacion_modelos(
                        (lens["family"], lens.get("model")), (family, model)
                    )
                    == "mismo"
                )
            if not same:
                continue
            family_without_table = (
                model is not None and linea_modelo(family, model) == ""
            )
            if model is None or family_without_table:
                violations.append(
                    f"lente {lens['backend_key']} {lens['backend']}/{lens['model']} "
                    f"(familia {lens['family']}) comparte familia con el {role} "
                    f"(familia {family}); lanza una lente de otro modelo; o "
                    "corrige la ficha si no nombra al que de verdad escribio o reviso"
                )
            else:
                violations.append(
                    f"lente {lens['backend_key']} {lens['backend']}/{lens['model']} "
                    f"es el mismo modelo que el {role} ({family}/{model}); lanza "
                    "una lente de otro modelo; o corrige la ficha si no nombra al "
                    "que de verdad escribio o reviso"
                )
    return violations


def family_unverifiable(
    author_family: str,
    reviewer_family: str,
    lenses: list[dict],
    author_model: str | None = None,
    reviewer_model: str | None = None,
) -> list[str]:
    """Nombra las lentes que no pueden identificarse frente a un papel.

    Before: las familias estan resueltas y los modelos pueden ser opcionales.
    During: solo evalua papeles con modelo declarado y propaga ``no_verificable``.
    After: devuelve lineas de rechazo sin I/O.
    """
    from scripts.flight.resolver_asignacion import relacion_modelos

    result: list[str] = []
    for lens in lenses:
        for role, family, model in (
            ("autor", author_family, author_model),
            ("revisor", reviewer_family, reviewer_model),
        ):
            if model is None:
                continue
            relation = relacion_modelos(
                (lens["family"], lens.get("model")), (family, model)
            )
            if relation == "no_verificable":
                result.append(
                    f"lente {lens['backend_key']} {lens['backend']}/{lens.get('model')} "
                    f"no se puede identificar frente al {role} ({family}/{model}); "
                    "lanza una lente de un modelo identificable; o corrige la ficha "
                    "si no nombra al que de verdad escribio o reviso"
                )
    return result


def _display_lab(laboratorio, family: str, backend_keys: dict | None) -> str:
    """Return a stable laboratory label for a family diagnostic."""
    if not isinstance(backend_keys, dict):
        return "desconocido"
    try:
        return laboratorio(family, backend_keys) or "desconocido"
    except (KeyError, TypeError, ValueError):
        return "desconocido"


def _role_detail(
    family: str,
    model: str | None,
    laboratorio,
    backend_keys: dict | None,
) -> str:
    """Render a role identity with its model and laboratory."""
    model_text = model or "sin-modelo"
    lab = _display_lab(laboratorio, family, backend_keys)
    return f"{family}/{model_text}, laboratorio {lab}"


def _family_detail_lines(
    lenses: list[dict],
    author_family: str,
    reviewer_family: str,
    author_model: str | None,
    reviewer_model: str | None,
    backend_keys: dict | None,
    remedy: str,
) -> list[str]:
    """Describe every counted lens and both declared roles for a gate failure."""
    from scripts.flight.resolver_asignacion import laboratorio

    author_detail = _role_detail(author_family, author_model, laboratorio, backend_keys)
    reviewer_detail = _role_detail(
        reviewer_family, reviewer_model, laboratorio, backend_keys
    )
    return [
        (
            f"lente {lens['backend_key']} {lens['backend']}/{lens.get('model')} "
            f"(laboratorio {_display_lab(laboratorio, lens['family'], backend_keys)}) "
            f"frente a autor ({author_detail}) y revisor ({reviewer_detail}); "
            f"{remedy}"
        )
        for lens in lenses
    ]


def check_family(  # noqa: C901
    ticket: str,
    candidate: str,
    project_root: Path | None,
    motor_root: Path,
    equivalencias: bool = True,
) -> tuple[int, list[str]]:
    """Comprueba c-13 para las lentes contadas del commit candidato.

    Before: `project_root` contiene la ficha y los artefactos del bucle, el
        canon P33 del motor esta disponible y el motor esta limpio.
    During: valida preflight, resuelve el candidato, lee ficha/canon, cuenta
        rondas sustantivas, resuelve cada familia desde MODEL_FAMILY_MAP y
        comprueba modelo, laboratorio y trazabilidad declarada de cada lente.
    After: devuelve rc 0 conforme; rc 1 si una lente es el mismo modelo que el
        autor o el revisor, si todas son el mismo modelo o si ninguna es de otro
        laboratorio; rc 2 si no puede medirse. Nunca fusiona ni escribe.
    """
    bad = _preflight(project_root, motor_root, False)
    if bad is not None or project_root is None:
        return 2, [
            f"NO VERIFICABLE familia {ticket}: {bad[1] if bad else 'project-root ausente'}"
        ]
    rc, candidate_sha = _git(
        motor_root, "rev-parse", "--verify", f"{candidate}^{{commit}}"
    )
    if rc != 0 or not candidate_sha:
        return 2, [f"NO VERIFICABLE familia {ticket}: candidato no resoluble"]
    ficha_path = project_root / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    canon_path = motor_root / ".agent" / "rules" / "common" / "vuelo_pilares.md"
    from scripts.check_loop_execution import (
        FamilyResolutionError,
        counted_lenses_for_commit,
        model_family,
    )

    if not ficha_path.is_file():
        if ticket in FROZEN_FAMILY_GRANDFATHER_IDS:
            return 0, [
                f"WARN grandfathered familia {ticket}: ficha ausente "
                f"(id completo {ticket})"
            ]
        return 2, [
            f"NO VERIFICABLE familia {ticket}: ficha ausente (id completo {ticket})"
        ]
    try:
        ficha_text = ficha_path.read_text(encoding="utf-8")
        try:
            declarations = parse_ficha_models(ficha_text)
        except FamilyCheckError as exc:
            missing = str(exc).startswith("falta la clave ")
            if missing and ticket in FROZEN_FAMILY_GRANDFATHER_IDS:
                return 0, [
                    f"WARN grandfathered familia {ticket}: ficha sin declaracion "
                    f"(id completo {ticket})"
                ]
            raise
        status = canon_p33_status(canon_path.read_text(encoding="utf-8"))
        if status != "RATIFICADA":
            reason = (
                "P33 ausente" if status is None else f"P33 no RATIFICADA ({status})"
            )
            return 2, [f"NO VERIFICABLE familia {ticket}: {reason}"]
        from scripts.ensemble_dispatch import MODEL_FAMILY_MAP

        records = counted_lenses_for_commit(
            project_root,
            candidate_sha,
            git_root=motor_root,
            equivalencias=equivalencias,
        )
        if not records:
            return 2, [f"NO VERIFICABLE familia {ticket}: cero lentes contadas"]
        author_family = model_family(*declarations["autor"], MODEL_FAMILY_MAP)
        reviewer_family = model_family(*declarations["revisor"], MODEL_FAMILY_MAP)
        lenses: list[dict] = []
        for record in records:
            family = model_family(record["backend"], record["model"], MODEL_FAMILY_MAP)
            lenses.append({**record, "family": family})
    except (
        OSError,
        FamilyCheckError,
        FamilyResolutionError,
        KeyError,
        ValueError,
    ) as exc:
        return 2, [f"NO VERIFICABLE familia {ticket}: {exc}"]
    backend_keys = {}
    try:
        from scripts.ensemble_dispatch import load_motor_config

        config = load_motor_config()
        backend_keys = config.get("ensemble_registry", {}).get("backend_keys", {})
    except (OSError, KeyError, TypeError, ValueError):
        backend_keys = {}
    violations = family_violations(
        author_family,
        reviewer_family,
        lenses,
        author_model=declarations["autor"][1],
        reviewer_model=declarations["revisor"][1],
    )
    equivalence_detail = _family_equivalence_lines(candidate_sha, records)
    if violations:
        return 1, [
            f"FAIL familia {ticket}: {len(violations)} violacion(es)",
            *violations,
            *equivalence_detail,
        ]
    unverifiable = family_unverifiable(
        author_family,
        reviewer_family,
        lenses,
        author_model=declarations["autor"][1],
        reviewer_model=declarations["revisor"][1],
    )
    if unverifiable:
        return 2, [
            f"NO VERIFICABLE familia {ticket}: modelo no identificable",
            *unverifiable,
            *equivalence_detail,
        ]
    from scripts.flight.resolver_asignacion import laboratorio, relacion_modelos

    if len(lenses) >= 2:
        pair_relations = [
            relacion_modelos(
                (left["family"], left.get("model")),
                (right["family"], right.get("model")),
            )
            for index, left in enumerate(lenses)
            for right in lenses[index + 1 :]
        ]
        if "distinto" not in pair_relations:
            if "no_verificable" in pair_relations:
                return 2, [
                    f"NO VERIFICABLE familia {ticket}: lentes sin modelo identificable",
                    *_family_detail_lines(
                        lenses,
                        author_family,
                        reviewer_family,
                        declarations["autor"][1],
                        declarations["revisor"][1],
                        backend_keys,
                        "lanza una lente de otro modelo",
                    ),
                    *equivalence_detail,
                ]
            return 1, [
                f"FAIL familia {ticket}: un solo voto, todas las lentes son el mismo modelo",
                *_family_detail_lines(
                    lenses,
                    author_family,
                    reviewer_family,
                    declarations["autor"][1],
                    declarations["revisor"][1],
                    backend_keys,
                    "lanza una lente de otro modelo",
                ),
                *equivalence_detail,
            ]
    author_lab = laboratorio(author_family, backend_keys)
    reviewer_lab = laboratorio(reviewer_family, backend_keys)
    if author_lab is None or reviewer_lab is None:
        return 2, [
            f"NO VERIFICABLE familia {ticket}: laboratorio de autor o revisor desconocido",
            *_family_detail_lines(
                lenses,
                author_family,
                reviewer_family,
                declarations["autor"][1],
                declarations["revisor"][1],
                backend_keys,
                "lanza una lente de otro laboratorio",
            ),
            *equivalence_detail,
        ]
    if not any(
        (lens_lab := laboratorio(lens["family"], backend_keys)) is not None
        and lens_lab not in {author_lab, reviewer_lab}
        for lens in lenses
    ):
        return 1, [
            f"FAIL familia {ticket}: ninguna lente es de otro laboratorio",
            *_family_detail_lines(
                lenses,
                author_family,
                reviewer_family,
                declarations["autor"][1],
                declarations["revisor"][1],
                backend_keys,
                "lanza una lente de otro laboratorio",
            ),
            *equivalence_detail,
        ]
    return 0, [
        f"OK familia {ticket} {len(lenses)} lentes contadas",
        *equivalence_detail,
    ]


def _cwd_toplevel() -> Path:
    """El toplevel git del cwd; si git no contesta, el propio cwd (el preflight lo rechaza)."""
    rc, top = _git(Path.cwd(), "rev-parse", "--show-toplevel")
    return Path(top) if rc == 0 and top else Path.cwd()


def main(argv: list[str] | None = None) -> int:
    """Before: argv trae `--ticket`, `--candidate` y `--project-root`. During: resuelve rutas
    y delega en `integrate`; una excepcion inesperada es NO VERIFICABLE, no traceback.
    After: rc 0/1/2 y el contrato en la primera linea de stdout."""
    ap = argparse.ArgumentParser(
        description="Audita e integra el ultimo commit de un ticket."
    )
    ap.add_argument("--ticket", required=True)
    ap.add_argument(
        "--candidate", required=True, help="ref o SHA a integrar (o a atestar)"
    )
    ap.add_argument(
        "--project-root", default="", help="destino (recibo, scorecard, contrato)"
    )
    ap.add_argument(
        "--motor-root", default="", help="worktree del vuelo; por defecto, el de cwd"
    )
    ap.add_argument(
        "--attest", action="store_true", help="solo audita un tip ya integrado"
    )
    ap.add_argument(
        "--cherry-pick",
        action="store_true",
        help="audita y aplica la ventana del ticket por cherry-pick",
    )
    ap.add_argument(
        "--prev-level", help="nivel de revision aplicado en la ronda anterior"
    )
    ap.add_argument(
        "--lower-reason", default=None, help="motivo explicito para bajar de completo"
    )
    ap.add_argument(
        "--llamada", default=None, help="numero unico de llamada a la puerta"
    )
    ap.add_argument(
        "--check-family",
        action="store_true",
        help="comprueba c-13 sin fusionar ni escribir recibo",
    )
    ap.add_argument(
        "--soltadas",
        nargs="+",
        action="extend",
        default=[],
        help="ficheros que la tanda no corrio; la puerta exige correrlos enteros",
    )
    args = ap.parse_args(argv)
    project_root = Path(args.project_root).resolve() if args.project_root else None
    motor_root = Path(args.motor_root).resolve() if args.motor_root else _cwd_toplevel()
    try:
        if args.llamada is not None and (args.attest or args.check_family):
            rc, lines = 2, ["NO VERIFICABLE --llamada solo vale al integrar"]
        elif args.soltadas and (args.attest or args.check_family):
            rc, lines = 2, ["NO VERIFICABLE --soltadas solo vale al integrar"]
        elif args.cherry_pick and args.attest:
            rc, lines = 2, ["NO VERIFICABLE --cherry-pick es excluyente con --attest"]
        elif args.cherry_pick and args.check_family:
            rc, lines = (
                2,
                ["NO VERIFICABLE --cherry-pick es excluyente con --check-family"],
            )
        elif args.check_family:
            rc, lines = check_family(
                args.ticket, args.candidate, project_root, motor_root
            )
        else:
            rc, lines = integrate(
                args.ticket,
                args.candidate,
                project_root,
                motor_root,
                args.attest,
                args.cherry_pick,
                args.prev_level,
                args.lower_reason,
                args.soltadas,
                args.llamada,
            )
    except Exception as exc:
        rc, lines = 2, [f"NO VERIFICABLE defecto del wrapper: {exc!r}"]
    print("\n".join(lines))
    return rc


if __name__ == "__main__":
    sys.exit(main())
