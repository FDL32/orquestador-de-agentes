"""Validate the post-cut P13 retro and emit its single-source template.

Before: the caller provides a destination, motor, and pipeline identifier.
During: the validator validates the retro after the last declared marker and,
        throughout the log, the declared destination of each improvisation.
After: the CLI emits a stable template or a fail-closed verdict with one final
       ``VERDICT`` line.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


MARKER_LINE = "<!-- FORMATO_RETRO_P13_V2 -->"
MARKER_PREFIX = "<!-- FORMATO_RETRO_P13_V2"
HEADER_FMT = "## RETRO POR PIPELINE (P13; {co}, {date})"
HEADER_RE = re.compile(
    r"^## RETRO POR PIPELINE \(P13; ([A-Za-z0-9._-]+), (\d{4}-\d{2}-\d{2})\)$"
)
CORTE_FMT = "- Corte: motor {motor}; destino {destino}"
CORTE_LINE_RE = re.compile(r"^- Corte: motor ([0-9a-f]{40}); destino ([0-9a-f]{40})$")
ESTADO_PROPUESTA_LINE = "- Estado: PROPUESTA"
DECISION_LINE_PREFIX = "- Decision:"
CIERRE_HEADING = "### Cierre de la retro"
NONCE_FMT = "- Nonce: {nonce} (loop-round)"
RONDA_FMT = "- Ronda: --ticket {ticket}"
NONCE_LINE_RE = re.compile(r"^- Nonce: ([0-9a-f]{32}) \(loop-round\)$")
NONCE_VALUE_RE = re.compile(r"^[0-9a-f]{32}$")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RETRO_NAME = "BITACORA_KAIZEN_vuelo24h.md"
_K_ROUND_FAILURES = {
    "cierre ausente",
    "cierre duplicado",
    "nonce ausente",
    "nonce duplicado",
    "nonce no emitido",
    "evaluacion de lentes no disponible",
}

_DESVIACION_RE = re.compile(r"desviacion", re.IGNORECASE)
_HEADING_RE = re.compile(r"^#{1,6}\s")
_DESTINO_LINE_RE = re.compile(
    r"^\s*(?:- )?Destino: (PROMOVER|CADUCA)(?:\s+(.*\S))?\s*$"
)
_REF_COMMIT_RE = re.compile(r"^commit:([0-9a-f]{7,40})$")
_REF_TICKET_RE = re.compile(r"^ticket:(WOT-\S+)$")
_BACKLOG_RELS = (
    ".agent/collaboration/backlog.md",
    ".agent/collaboration/_archive/backlog_done.md",
)


def _load_loop_execution(motor_root: Path):
    """Load the loop auditor from the requested motor checkout.

    Before: ``motor_root`` names a checkout containing ``scripts``.
    During: resolve the module by absolute path and make its own imports
            independent of the process current directory.
    After: return the loaded module or raise the original import exception.
    """

    script = motor_root / "scripts" / "check_loop_execution.py"
    spec = importlib.util.spec_from_file_location("_retro_p13_loop_execution", script)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {script}")
    repo_root = script.resolve()
    while repo_root != repo_root.parent and not (repo_root / "scripts").is_dir():
        repo_root = repo_root.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git_head(root: Path) -> str:
    """Read one repository HEAD without changing either repository.

    Before: ``root`` is an existing git checkout.
    During: execute ``git rev-parse HEAD`` with captured output.
    After: return the trimmed SHA or raise ``RuntimeError`` on any git error.
    """

    completed = subprocess.run(  # noqa: S603
        ["git", "-C", str(root), "rev-parse", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or "git rev-parse fallo"
        raise RuntimeError(detail)
    sha = completed.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("HEAD no es un SHA40")
    return sha


def _commit_exists(root: Path, sha: str) -> bool:
    """Return whether ``sha`` resolves to a commit in ``root``."""

    completed = subprocess.run(  # noqa: S603
        ["git", "-C", str(root), "cat-file", "-e", f"{sha}^{{commit}}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0


def _resolve_bitacora(project_root: Path, explicit: Path | None) -> Path:
    """Resolve exactly one flight log unless the caller supplied a path."""

    if explicit is not None:
        return explicit
    candidates = sorted(
        (
            path
            for path in (project_root / ".agent" / "runtime" / "flight").glob(
                f"*/diseno/{_RETRO_NAME}"
            )
            if path.is_file()
        ),
        key=lambda path: str(path),
    )
    if len(candidates) != 1:
        raise ValueError(f"bitacora no resuelta ({len(candidates)} candidatas)")
    return candidates[0]


def _read_state(project_root: Path, pipeline: str) -> dict[str, Any]:
    """Read and validate the close state, using first-run defaults if absent."""

    path = (
        project_root / ".agent" / "runtime" / "pipeline_close" / pipeline / "state.json"
    )
    if not path.exists():
        return {
            "head_at_retro": {"motor": None, "destino": None},
            "pending_k_failures": [],
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"estado ilegible ({path}): {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"estado ilegible ({path}): JSON no es un objeto")
    heads = data.get("head_at_retro")
    pending = data.get("pending_k_failures")
    if (
        not isinstance(heads, dict)
        or "motor" not in heads
        or "destino" not in heads
        or not isinstance(pending, list)
        or any(
            not isinstance(item, dict) or not isinstance(item.get("id"), str)
            for item in pending
        )
    ):
        raise ValueError(f"estado ilegible ({path}): forma invalida")
    return {"head_at_retro": heads, "pending_k_failures": pending}


def _blocks(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Split one retro section into its level-three blocks."""

    positions = [index for index, line in enumerate(lines) if line.startswith("### ")]
    result: list[tuple[str, list[str]]] = []
    for offset, start in enumerate(positions):
        end = positions[offset + 1] if offset + 1 < len(positions) else len(lines)
        heading = lines[start]
        title = heading if heading == CIERRE_HEADING else heading[4:]
        result.append((title, lines[start + 1 : end]))
    return result


def _fail(causes: list[str], cause: str) -> None:
    """Append one cause once, preserving the order in which it was found."""

    if cause not in causes:
        causes.append(cause)


def _result(causes: list[str], extra: list[str] | None = None) -> int:
    """Print the stable validator contract and return its process status."""

    for cause in causes:
        print(f"FAIL: {cause}")
    for line in extra or []:
        print(line)
    print("VERDICT: FAIL" if causes else "VERDICT: GREEN")
    return 1 if causes else 0


def _ascii(text: str) -> str:
    """Keep close_pipeline output safe for the console code page.

    Before: ``text`` may contain Unicode from a retro title.
    During: encode with backslash replacement and decode as ASCII.
    After: return text that cannot fail the guard's console capture.

    close_pipeline captures the output with the console code page, so a title
    with an arrow would make the guard fail.
    """

    return text.encode("ascii", "backslashreplace").decode("ascii")


def _retro_ticket(pipeline: str) -> str:
    """Build the fixed ticket name for one retro pipeline.

    Before: ``pipeline`` identifies the close being validated.
    During: prefix the pipeline identifier with the P13 retro namespace.
    After: return the exact ticket expected by the template and validator.
    """

    return f"RETRO-P13-{pipeline}"


def _foreign_round_cause(
    module: Any, project_root: Path, nonce: str, expected_ticket: str
) -> str | None:
    """Return a cause when the nonce has a round for another ticket.

    Before: ``module`` provides the scorecard reader and ``nonce`` identifies
            the retro round being validated.
    During: inspect every matching round in scorecard order and deduplicate
            foreign ticket labels while preserving their first appearance.
    After: return an ASCII-safe failure cause or ``None`` for an exact match.
    """

    rows, _sha = module._read_scorecard(project_root)
    foreign: list[str] = []
    for row in rows:
        if row.get("challenge_nonce") != nonce or row.get("event", "ronda") != "ronda":
            continue
        ticket = row.get("ticket")
        label = "(sin ticket)" if ticket is None or ticket == "" else str(ticket)
        if ticket != expected_ticket and label not in foreign:
            foreign.append(label)
    if not foreign:
        return None
    return _ascii(
        f"ronda de otra cosa: nonce {nonce[:12]} pedido para "
        f"{', '.join(foreign)}; se esperaba {expected_ticket}"
    )


def _improvisaciones(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Collect improvisation entries and their body lines in source order.

    Before: ``lines`` contains the complete flight log.
    During: identify headings or top-level bullets containing DESVIACION and
            retain their following body lines.
    After: return ``(title, body)`` pairs in log order.
    """

    entradas: list[tuple[str, list[str]]] = []
    current: tuple[str, list[str]] | None = None
    under_heading = False
    for line in lines:
        heading = _HEADING_RE.match(line) is not None
        bullet = line.startswith("- ") and _DESTINO_LINE_RE.match(line) is None
        if heading or (bullet and not under_heading):
            current = None
            is_entry = _DESVIACION_RE.search(line) is not None
            under_heading = heading and is_entry
            if is_entry:
                current = (line.lstrip("#- ").strip(), [])
                entradas.append(current)
        elif current is not None:
            current[1].append(line)
    return entradas


def _is_ancestor(root: Path, sha: str) -> bool:
    """Return whether ``sha`` is an ancestor of the repository HEAD.

    Before: ``root`` is a Git repository and ``sha`` resolves to a commit.
    During: ask Git whether the commit is an ancestor of HEAD.
    After: return true only for a successful ancestry check.
    """

    completed = subprocess.run(  # noqa: S603
        ["git", "-C", str(root), "merge-base", "--is-ancestor", sha, "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0


def _ticket_en_backlog(project_root: Path, ticket: str) -> bool:
    """Return whether ``ticket`` appears as an exact backlog row cell.

    Before: ``project_root`` is the destination containing the backlog files.
    During: read each supported backlog as UTF-8 and inspect pipe-delimited
            rows, ignoring unreadable files.
    After: return true only when the ticket occupies the second cell of a row.
    """

    for relative in _BACKLOG_RELS:
        try:
            text = (project_root / relative).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        for line in text.splitlines():
            if not line.strip().startswith("|"):
                continue
            cells = [cell.strip() for cell in line.split("|")]
            if len(cells) > 2 and cells[2] == ticket:
                return True
    return False


def _resolver_ref(ref: str, motor_root: Path, project_root: Path) -> tuple[bool, str]:
    """Resolve a promotion reference against Git ancestry or backlog rows.

    Before: ``ref`` is a candidate commit or ticket reference.
    During: verify commit existence and ancestry, or exact ticket-row presence.
    After: return a boolean result and a stable human-readable explanation.
    """

    commit = _REF_COMMIT_RE.fullmatch(ref)
    if commit is not None:
        sha = commit.group(1)
        exists = False
        for repo, root in (("motor", motor_root), ("destino", project_root)):
            if not _commit_exists(root, sha):
                continue
            exists = True
            if _is_ancestor(root, sha):
                return True, f"{ref} integrado en {repo}"
        if exists:
            return False, f"{ref} no es ancestro de HEAD"
        return False, f"{ref} no existe en motor ni en destino"
    ticket = _REF_TICKET_RE.fullmatch(ref)
    if ticket is not None:
        if _ticket_en_backlog(project_root, ticket.group(1)):
            return True, f"{ref} con fila en el backlog"
        return False, f"{ref} sin fila en el backlog"
    return False, f"referencia no valida: {ref or 'vacia'}"


def _check_destino(
    lines: list[str], args: argparse.Namespace, causes: list[str]
) -> None:
    """Validate promotion destinations declared by improvisation entries.

    Before: ``lines`` is the full log and ``args`` names both repositories.
    During: resolve every PROMOVER destination and append failures once.
    After: print destination evidence without changing unrelated K criteria.
    """

    entradas = _improvisaciones(lines)
    evaluadas = 0
    for title, body in entradas:
        marks = [
            mark for line in body if (mark := _DESTINO_LINE_RE.match(line)) is not None
        ]
        refs = [mark.group(2) or "" for mark in marks if mark.group(1) == "PROMOVER"]
        if not refs:
            continue
        evaluadas += 1
        for ref in refs:
            vale, detalle = _resolver_ref(ref, args.motor_root, args.project_root)
            if vale:
                print(_ascii(f"DESTINO: {title[:80]}: {detalle}"))
            else:
                _fail(
                    causes,
                    _ascii(
                        f"PROMOVER sin integrar ni fichar: {title[:80]} ({detalle})"
                    ),
                )
    if entradas:
        print(
            f"DESTINO: {evaluadas} evaluadas; "
            f"{len(entradas) - evaluadas} no bloqueantes"
        )


def _emit_template(args: argparse.Namespace) -> int:
    """Emit a template using the supplied real nonce and live repository SHAs."""

    if not NONCE_VALUE_RE.fullmatch(args.nonce):
        print("nonce invalido", file=sys.stderr)
        return 2
    if not _DATE_RE.fullmatch(args.date) or not _CO_RE.fullmatch(args.co):
        print("co o date invalido", file=sys.stderr)
        return 2
    if not 0 <= args.entries <= 50:
        print("entries fuera de rango", file=sys.stderr)
        return 2
    try:
        motor = _git_head(args.motor_root)
        destino = _git_head(args.project_root)
    except (OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    lines = [MARKER_LINE, HEADER_FMT.format(co=args.co, date=args.date)]
    lines.append(CORTE_FMT.format(motor=motor, destino=destino))
    for index in range(1, args.entries + 1):
        lines.extend(
            [
                "",
                f"### E{index} (<titulo>)",
                "- Indicador: <texto>",
                ESTADO_PROPUESTA_LINE,
                f"{DECISION_LINE_PREFIX} <texto>",
            ]
        )
    lines.extend(
        [
            "",
            CIERRE_HEADING,
            NONCE_FMT.format(nonce=args.nonce),
            RONDA_FMT.format(ticket=_retro_ticket(args.pipeline)),
        ]
    )
    lines.extend(
        [
            f"- Commit: {motor}",
            "- Emisor: <BA-id>",
            "- Veredicto <BA-id>: <DECISION ...>",
        ]
    )
    print("\n".join(lines))
    return 0


def _validate(args: argparse.Namespace) -> int:  # noqa: C901 - ordered contract steps
    """Validate the target retro in ordered fail-closed steps."""

    causes: list[str] = []
    equivalence_detail: list[str] = []
    try:
        bitacora = _resolve_bitacora(args.project_root, args.bitacora)
        lines = bitacora.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return _result(["bitacora ilegible"])
    except ValueError as exc:
        return _result([str(exc)])

    try:
        state = _read_state(args.project_root, args.pipeline)
    except ValueError as exc:
        return _result([str(exc)])

    marker_indices = [
        index for index, line in enumerate(lines) if line.startswith(MARKER_PREFIX)
    ]
    if not marker_indices:
        return _result([f"sin corte declarado (falta el marcador {MARKER_LINE})"])
    marker_index = marker_indices[-1]
    if lines[marker_index] != MARKER_LINE:
        return _result([f"marcador alterado en linea {marker_index + 1}"])

    header_index = marker_index + 1
    while header_index < len(lines) and not lines[header_index].strip():
        header_index += 1
    if header_index >= len(lines) or HEADER_RE.fullmatch(lines[header_index]) is None:
        return _result(["marcador sin retro inmediatamente despues"])

    section_end = len(lines)
    for index in range(header_index + 1, len(lines)):
        if lines[index].startswith("## ") and not lines[index].startswith("### "):
            section_end = index
            break
    section = lines[header_index:section_end]
    blocks = _blocks(section)
    entries = [(title, body) for title, body in blocks if title != CIERRE_HEADING]
    closure_blocks = [body for title, body in blocks if title == CIERRE_HEADING]

    corte_lines = [line for line in section if CORTE_LINE_RE.fullmatch(line)]
    if len(corte_lines) != 1:
        _fail(causes, "corte ausente/invalido")
        corte = None
    else:
        corte = CORTE_LINE_RE.fullmatch(corte_lines[0])
        if corte is None:
            return _result(["corte ausente/invalido"])
        declared = {"motor": corte.group(1), "destino": corte.group(2)}
        for repo, root in (("motor", args.motor_root), ("destino", args.project_root)):
            if not _commit_exists(root, declared[repo]):
                _fail(causes, f"sha de corte invalido para {repo}")
            fixed = state["head_at_retro"].get(repo)
            if fixed is not None and declared[repo] != fixed:
                _fail(causes, f"corte declarado distinto del ya fijado para {repo}")

    proposed = sum(ESTADO_PROPUESTA_LINE in body for _title, body in entries)
    if proposed > 5:
        _fail(causes, f"{proposed} entradas PROPUESTA (maximo 5)")

    for title, body in entries:
        decisions = [
            line[len(DECISION_LINE_PREFIX) :].strip()
            for line in body
            if line.startswith(DECISION_LINE_PREFIX)
        ]
        if not any(decisions):
            _fail(causes, f"entrada sin Decision: {title}")

    if not closure_blocks:
        _fail(causes, "cierre ausente")
    elif len(closure_blocks) > 1:
        _fail(causes, "cierre duplicado")

    nonce: str | None = None
    if len(closure_blocks) == 1:
        nonce_lines = [
            match.group(1)
            for line in closure_blocks[0]
            if (match := NONCE_LINE_RE.fullmatch(line)) is not None
        ]
        if not nonce_lines:
            _fail(causes, "nonce ausente")
        elif len(nonce_lines) > 1:
            _fail(causes, "nonce duplicado")
        else:
            nonce = nonce_lines[0]

    if corte is not None and len(closure_blocks) == 1 and nonce is not None:
        try:
            module = _load_loop_execution(args.motor_root)
            verdicts = module.audit(
                args.project_root,
                commit_shas=[corte.group(1)],
                deliverable_type="documentation",
                incluir_retro=True,
            )
            if not isinstance(verdicts, list) or not verdicts:
                raise ValueError("lista de veredictos vacia")
            verdict = verdicts[0]
            formatter = getattr(module, "equivalence_lines", None)
            if isinstance(verdict, dict) and callable(formatter):
                matching = [
                    item
                    for item in verdict.get("equivalentes", [])
                    if isinstance(item, dict) and item.get("nonce") == nonce
                ]
                equivalence_detail = formatter(corte.group(1), matching)
            per_nonce = verdict.get("per_nonce") if isinstance(verdict, dict) else None
            if not isinstance(per_nonce, list):
                raise ValueError("per_nonce ausente")
            entry = next(
                (
                    item
                    for item in per_nonce
                    if isinstance(item, dict) and item.get("nonce") == nonce
                ),
                None,
            )
            if entry is None:
                _fail(causes, "nonce no emitido")
            elif (
                foreign_cause := _foreign_round_cause(
                    module,
                    args.project_root,
                    nonce,
                    _retro_ticket(args.pipeline),
                )
            ) is not None:
                _fail(causes, foreign_cause)
            elif not entry.get("ok"):
                distinct = entry.get("distinct")
                minimum = verdict.get("min_aplicado", verdict.get("min_distinct"))
                if not isinstance(distinct, int) or not isinstance(minimum, int):
                    raise ValueError("veredicto sin minimos")
                _fail(causes, f"{distinct}/{minimum} lentes distintas")
        except Exception as exc:  # fail-closed audit boundary
            if not any(
                cause in {"nonce no emitido"} or cause.endswith("lentes distintas")
                for cause in causes
            ):
                detail = str(exc).strip() or type(exc).__name__
                _fail(causes, f"evaluacion de lentes no disponible ({detail})")

    pending = state["pending_k_failures"]
    if not pending:
        print("K-DELTA: sin pendientes")
    else:
        cited = [
            item["id"]
            for item in pending
            if any(item["id"] in line for _title, body in entries for line in body)
        ]
        missing = [item["id"] for item in pending if item["id"] not in cited]
        for item_id in missing:
            _fail(causes, f"{item_id} sin cita")
        if not missing:
            print(f"K-DELTA: {len(cited)} pendientes citados")

    _check_destino(lines, args, causes)

    warnings = [
        f"AVISO USUARIO: K sin ronda valida de lentes ({cause}); K queda en FAIL, sin estado degradado."
        for cause in causes
        if (
            cause in _K_ROUND_FAILURES
            or cause.endswith("lentes distintas")
            or cause.startswith("evaluacion de lentes no disponible")
            or cause.startswith("ronda de otra cosa")
        )
    ]
    if causes:
        return _result(causes, [*warnings, *equivalence_detail])
    if corte is None:
        return _result(["corte ausente/invalido"])
    print(f"HEAD_AT_RETRO motor={corte.group(1)} destino={corte.group(2)}")
    print(f"K_CUT motor={corte.group(1)} destino={corte.group(2)}")
    for line in equivalence_detail:
        print(line)
    print("VERDICT: GREEN")
    return 0


def _parser() -> argparse.ArgumentParser:
    """Build the two explicit CLI modes."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--motor-root", type=Path, required=True)
    parser.add_argument("--pipeline")
    parser.add_argument("--bitacora", type=Path)
    parser.add_argument("--emit-template", action="store_true")
    parser.add_argument("--co")
    parser.add_argument("--date")
    parser.add_argument("--nonce")
    parser.add_argument("--entries", type=int, default=1)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse the CLI and select template emission or validation."""

    args = _parser().parse_args(argv)
    if args.emit_template:
        if (
            args.co is None
            or args.date is None
            or args.nonce is None
            or not args.pipeline
        ):
            print(
                "--co, --date, --nonce y --pipeline son obligatorios",
                file=sys.stderr,
            )
            return 2
        return _emit_template(args)
    if not args.pipeline:
        print("--pipeline es obligatorio", file=sys.stderr)
        return 2
    return _validate(args)


if __name__ == "__main__":
    raise SystemExit(main())
