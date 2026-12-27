#!/usr/bin/env python3
"""Session Closeout Orchestrator - unified session close pipeline.

Before (Pre-condiciones):
    - El repositorio debe existir con la estructura .agent/ canA3nica.
    - `events.jsonl` debe existir en `.agent/runtime/events/` (puede estar vacAo).
    - `work_plan.md` debe existir en `.agent/collaboration/` como fallback de tickets.
    - Scripts orquestados (`prepush_check.py`, `local_audit.py`, etc.) deben existir
      en `scripts/` relativo a project_root.

During (Proceso y Recursos):
    - Resuelve la ventana de sesion desde el ultimo `session_close_report.md` o desde
      el primer evento de `events.jsonl` (first-run fallback).
    - Resuelve tickets con prioridad: explicitos CLI > detectados en ventana > activo de work_plan.
    - Ejecuta en secuencia: prepush_check (bloqueante), local_audit (informativo),
      validate_ticket_prose (informativo), session_close_observations (por ticket),
      memory_consolidate (unless --skip-slow), archivadores, verificacion de portabilidad.
    - Genera `.agent/runtime/memory/session_close_report.md` con PASS/WARN/FAIL por paso.
    - El paso `mark_work_plan_certified` anota los planes cuyo ticket ya cerro.
    - En `--dry-run` genera el preview en `.agent/runtime/tmp/` sin tocar el
      reporte durable.

After (Post-condiciones y Errores):
    - Exit code 0 si el cierre completo pasa (prepush_check OK + sin errores fatales).
    - Exit code 1 si prepush_check falla o hay errores fatales en pasos bloqueantes.
    - El reporte durable se escribe solo en el cierre real.
    - `git status --short` queda limpio tras `--dry-run`.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# absolute path while cwd points at repo_destino.
_MOTOR_ROOT_BOOTSTRAP = Path(__file__).resolve().parent.parent
if str(_MOTOR_ROOT_BOOTSTRAP) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT_BOOTSTRAP))

# Constants
from bus.state_machine import terminal_state_strings  # noqa: E402
from bus.ticket_id import TICKET_ID_PATTERN  # noqa: E402
from scripts.closeout_steps.archival import (  # noqa: E402
    _can_prove_close as _archival_can_prove_close,
    step_archive_arranques as _step_archive_arranques_impl,
    step_archive_collaboration as _step_archive_collaboration_impl,
    step_archive_event_bus as _step_archive_event_bus_impl,
    step_archive_execution_log as _step_archive_execution_log_impl,
    step_archive_manager_feedback as _step_archive_manager_feedback_impl,
    step_purge_arranques_archive as _step_purge_arranques_archive_impl,
    step_rotate_kilo_logs as _step_rotate_kilo_logs_fn,
)
from scripts.closeout_steps.gates import (  # noqa: E402
    step_hilo_failed_detector as _step_hilo_failed_detector_impl,
    step_integration_receipts as _step_integration_receipts_impl,
    step_latido_alert_wiring as _step_latido_alert_wiring_impl,
    step_latido_parity as _step_latido_parity_impl,
    step_local_audit as _step_local_audit_impl,
    step_manifest_check as _step_manifest_check_impl,
    step_prepush_check as _step_prepush_check_impl,
    step_quota_index_drift as _step_quota_index_drift_impl,
    step_roster_matches_acting_thread as _step_roster_matches_acting_thread_impl,
    step_validate_ticket_prose as _step_validate_ticket_prose_impl,
)
from scripts.closeout_steps.memory_health import (  # noqa: E402
    step_memory_health as _step_memory_health_impl,
)
from scripts.closeout_steps.observations import (  # noqa: E402
    step_memory_consolidate as _step_memory_consolidate_impl,
    step_session_observations as _step_session_observations_impl,
    step_upstream_learnings_ttl as _step_upstream_learnings_ttl_impl,
)
from scripts.closeout_steps.rotation import (  # noqa: E402
    is_lock_alive as _rotation_is_lock_alive,
    parse_review_queue as _rotation_parse_review_queue,
    step_cleanup_builder_session as _step_cleanup_builder_session_impl,
    step_git_clean as _step_git_clean_impl,
    step_rotate_bitacora_vuelo as _step_rotate_bitacora_vuelo_fn,
    step_rotate_review_queue as _step_rotate_review_queue_impl,
)
from scripts.closeout_steps.support import (  # noqa: E402
    check_portability as _check_portability_impl,
    check_versioned_filenames as _check_versioned_filenames_impl,
    find_last_report_timestamp as _find_last_report_timestamp_impl,
    generate_report as _generate_report_impl,
    get_ticket_close_timestamps as _get_ticket_close_timestamps_impl,
    parse_timestamp as _parse_timestamp_impl,
    process_diagnostic as _process_diagnostic_impl,
    read_events as _read_events_impl,
    run_script as _run_script_impl,
)
from scripts.manager_feedback_helpers import (  # noqa: E402
    extract_ticket_id_from_feedback as _canonical_extract_ticket_id_from_feedback,
    find_manager_feedback_files as _canonical_find_manager_feedback_files,
)


# WOT-2026-013n: align with shared terminality authority + HUMAN_GATE (close ts).
TERMINAL_STATES = set(terminal_state_strings()) | {"HUMAN_GATE"}

BUILDER_LOCK_REL = Path(".agent") / "runtime" / "builder_lock.txt"
SUPERVISOR_LOCK_REL = Path(".agent") / "runtime" / "supervisor_lock.txt"

REVIEW_QUEUE_REL = Path(".agent") / "collaboration" / "review_queue.md"
REVIEW_QUEUE_ARCHIVE_DIR_REL = Path(".agent") / "collaboration" / "archive"

MANAGER_FEEDBACK_ARCHIVE_DIR_REL = (
    Path(".agent") / "collaboration" / "archive" / "manager_feedback"
)

KEEP_ENTRIES = 10
SIZE_WARN_THRESHOLD = 50 * 1024  # 50 KB advisory threshold

LOCK_TTL_MINUTES = 15

# R13a: Kilo log rotation constants
KILO_LOG_COMPRESS_DAYS = 7
KILO_LOG_DELETE_DAYS = 30
KILO_LOG_INACTIVE_MINUTES = 10

# R13b: Bitacora vuelo rotation constants
BITACORA_KEEP_ENTRIES = 50
BITACORA_ARCHIVE_DIR_REL = Path(".agent") / "collaboration" / "archive"
BITACORA_GLOB_PATTERN = "**/BITACORA*.md"

PORTABILITY_SCAN_DIRS = ("docs", "markdowns", "skills", ".agent/rules")

PORTABILITY_SCAN_EXTRA = ("README.md", "PROJECT.md")

PORTABILITY_SCAN_GLOBS = ("*.py", "*.ps1", "*.md", "MANIFEST*")

REPORT_REL = Path(".agent") / "runtime" / "memory" / "session_close_report.md"
DRY_RUN_REPORT_REL = Path(".agent") / "runtime" / "tmp" / "session_close_report.md"

EVENTS_REL = Path(".agent") / "runtime" / "events" / "events.jsonl"

WORK_PLAN_REL = Path(".agent") / "collaboration" / "work_plan.md"

LOOP_EXECUTION_TARGETS_REL = (
    Path(".agent") / "collaboration" / "loop_execution_targets.txt"
)
LOOP_EXECUTION_PHASE = "MANAGER_REVIEW"

# WOT-2026-058o: token de procedencia que el UNICO escritor legitimo del
# fichero (`_step_write_loop_execution_targets`, via --session-close) estampa
# en cada linea. El consumidor (`run_loop_execution_check`, prepush_check.py)
# rechaza un target sin este token cuyo commit ya este en origin/main.
LOOP_TARGETS_SOURCE_TOKEN = "source=session-close"  # noqa: S105

BACKLOG_REL = Path(".agent") / "collaboration" / "backlog.md"
BACKLOG_ARCHIVE_REL = Path(".agent") / "collaboration" / "_archive" / "backlog_done.md"
EXECUTION_LOG_REL = Path(".agent") / "collaboration" / "execution_log.md"

# WOT-2026-104e: marcador textual que una entrada 2.5.j (PROCESS IMPROVEMENT
# PROPOSAL, prompts/orchestrator_session_close_full_audit.md, sub-bloque 2.5.j) deja en
# una superficie persistente -- backlog_ticket/memory_candidate con prefijo
# [PROCESO-CIERRE], o esta linea literal en execution_log.md cuando 2.5.j no
# encontro nada que proponer. Ver .agent/planning/PROPUESTA_mejora_continua_
# cierre_backlog_triage_20261018.md seccion 2.1 (revisada tras bucle DBL-3).
PROCESS_IMPROVEMENT_TAG = "[PROCESO-CIERRE]"
PROCESS_IMPROVEMENT_NO_FINDINGS_MARKER = "2.5.j: sin_hallazgos_declarado"
# WOT-2026-104e (ronda 2 DBL-4, hallazgo real kilo_deepseek BA07): anclado a
# inicio de linea y con fences stripeados ANTES de buscar -- mismo patron que
# scripts/check_process_decision_search.py, evitando el falso PASS de una cita
# o un ejemplo de codigo que menciona el marcador sin declararlo de verdad.
_PROCESS_IMPROVEMENT_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_PROCESS_IMPROVEMENT_TAG_RE = re.compile(r"^.*\[PROCESO-CIERRE\].*$", re.MULTILINE)
# Exige justificacion NO VACIA tras el "--" (ronda 1 DBL-3 lo pedia; el codigo
# original lo omitia -- hallazgo real de la ronda 2, no cosmetico).
_PROCESS_IMPROVEMENT_NO_FINDINGS_RE = re.compile(
    r"^.*2\.5\.j:\s*sin_hallazgos_declarado\s*--\s*\S.*$", re.MULTILINE
)

DELIVERABLE_TYPE_RE = re.compile(r"deliverable_type:\s*([^\s|]+)")

SCRIPTS_DIR = "scripts"

TICKET_RE = re.compile(TICKET_ID_PATTERN)

WORK_PLAN_MARKER_PREFIX = "- **Anotado por el cierre:**"
WORK_PLAN_ID_RE = re.compile(r"-?\s*\*\*ID:\*\*\s*(" + TICKET_RE.pattern + r")")
_WORK_PLAN_LINE_BREAK_RE = re.compile(r"\r\n|\n|\r")

TICKET_ID_FILENAME_RE = re.compile(r"(?i)(?:[A-Z]{2,3}|PLAN)[_-]\d{4}[_-]\d{3}[a-z]?")


@dataclass
class StepResult:
    """Result of a single closeout step."""

    name: str
    # NOT_VERIFIED (WOT-2026-040y): the step did not run, so its outcome is
    # unknown. Distinct from SKIP, which means "deliberately not applicable".
    status: str  # PASS, WARN, FAIL, SKIP, NOT_VERIFIED
    detail: str = ""
    blocking: bool = False


@dataclass
class CloseoutReport:
    """Aggregated closeout report."""

    session_start: str = ""
    session_end: str = ""
    tickets: list[str] = field(default_factory=list)
    steps: list[StepResult] = field(default_factory=list)
    dry_run: bool = False
    skip_slow: bool = False

    @property
    def overall_status(self) -> str:
        """Overall status, honoring each step's ``blocking`` flag (WOT-2026-013m).

        FAIL only if a step that FAILED is ``blocking=True``. A FAILED step that
        is ``blocking=False`` (e.g. ``versioned_filenames``) is informative and
        degrades to WARN, not FAIL: it must not force ``--session-close`` to
        exit 1 when no genuinely blocking gate failed. Before 013m this returned
        FAIL on ANY FAIL regardless of the flag, contradicting this docstring and
        blocking sessions on non-blocking findings.

        WOT-2026-040y: a blocking step reporting ``NOT_VERIFIED`` never ran, so
        this can never return PASS -- absence of evidence is not evidence of
        health. It degrades to WARN rather than FAIL: nothing failed, we simply
        do not know, and calling that FAIL would be its own false signal.
        """
        if any(s.status == "FAIL" and s.blocking for s in self.steps):
            return "FAIL"
        statuses = [s.status for s in self.steps]
        if "FAIL" in statuses or "WARN" in statuses:
            return "WARN"
        if any(s.status == "NOT_VERIFIED" and s.blocking for s in self.steps):
            return "WARN"
        return "PASS"


def _run_script(
    script_name: str,
    args: list[str],
    project_root: Path,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Run a script from the scripts/ directory relative to project_root."""
    return _run_script_impl(
        script_name,
        args,
        project_root,
        scripts_dir=SCRIPTS_DIR,
        timeout=timeout,
    )


def _process_diagnostic(
    result: subprocess.CompletedProcess[str],
    *,
    limit: int = 500,
) -> str:
    """Return actionable subprocess output, preferring stdout then stderr."""
    return _process_diagnostic_impl(result, limit=limit)


def _read_events(project_root: Path) -> list[dict[str, Any]]:
    """Read all events from events.jsonl."""
    return _read_events_impl(project_root, events_rel=EVENTS_REL)


def _find_last_report_timestamp(project_root: Path) -> str | None:
    """Find the timestamp from the most recent session_close_report.md."""
    return _find_last_report_timestamp_impl(project_root, report_rel=REPORT_REL)


def _parse_timestamp(ts_str: str) -> datetime | None:
    """Parse an ISO-ish timestamp string to datetime."""
    return _parse_timestamp_impl(ts_str)


def _resolve_session_window(
    project_root: Path,
) -> tuple[datetime | None, str]:
    """Resolve the session window start timestamp.

    Before: events.jsonl and session_close_report.md may or may not exist.
    During: Checks for last report timestamp; falls back to first event.
    After: Returns (start_datetime, source_description).
    """
    last_ts_str = _find_last_report_timestamp(project_root)
    if last_ts_str:
        dt = _parse_timestamp(last_ts_str)
        if dt is not None:
            return dt, f"from last report ({last_ts_str})"

    events = _read_events(project_root)
    if events:
        first_ts = events[0].get("timestamp", "")
        dt = _parse_timestamp(first_ts)
        if dt is not None:
            return dt, f"from first event ({first_ts})"

    return None, "no events or reports found"


def _productive_commits_and_ids(
    root: Path,
    window_start: datetime | None,
) -> tuple[bool, list[str]]:
    """Productive commits of ONE repo after window_start + the ticket ids named.

    WOT-2026-040e (per-repo split wired by WOT-2026-061c): the single-root body
    of `_has_productive_commits`. Before 061c the two-repo loop and the ID
    harvest lived inline, so a per-root consumer had to duplicate the scan --
    duplication that is exactly how a harvest and the BUS-VACIO gate drift
    apart. Both now share this one.

    Before: `root` is a git working tree; window_start may be None.
    During: one read-only ``git log --oneline --since=<window_start>`` in `root`;
        ids extracted with the canonical TICKET_RE from each subject (inclusive:
        every ticket MENTIONED, per 058j).
    After: returns (found, [ids]); (False, []) on git failure or empty output.
    """
    since_args: list[str] = []
    if window_start is not None:
        since_args = [f"--since={window_start.strftime('%Y-%m-%dT%H:%M:%S')}"]

    try:
        result = subprocess.run(  # noqa: S603
            ["git", "log", "--oneline", *since_args],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False, []
    if result.returncode != 0 or not result.stdout.strip():
        return False, []
    ids: list[str] = []
    for line in result.stdout.splitlines():
        for match in TICKET_RE.findall(line):
            if match not in ids:
                ids.append(match)
    return True, ids


def _has_productive_commits(
    project_root: Path,
    motor_root: Path,
    window_start: datetime | None,
) -> tuple[bool, list[str]]:
    """Check for productive commits in either repo after window_start.

    WOT-2026-040e. Detects the 'BUS VACIO' scenario: commits exist but the
    event bus has 0 events for them. Used to distinguish a maintenance session
    (no commits, no events -> legitimate) from a session with productive work
    that failed to emit events (commits exist, 0 events -> blocking).

    WOT-2026-058j. Returns ``(has_commits, ticket_ids)`` instead of a bare
    bool: the SAME ``git log`` invocation now also harvests the ticket IDs
    named in the commit subjects. The closeout emits a bus signal for them
    (see ``_emit_session_close_recorded``); without a harvest the signal has no
    ticket_id exactly in the case that fails. The harvest is deliberately
    inclusive -- every ticket MENTIONED in a window subject, not only "closed"
    ones: an extra id certifies nothing false, a missing id reproduces the
    refusal.

    WOT-2026-061c: the per-repo scan moved to `_productive_commits_and_ids`;
    this function keeps its exact merge semantics (either repo -> found; ids
    deduplicated motor-first) and is now a thin two-root aggregation of the
    shared helper.

    Before: motor_root is resolvable, window_start may be None.
    During: Runs ``git log --oneline --since=<window_start>`` in both motor
        and destino repos, counting matching commits and extracting IDs from
        their subjects with the canonical TICKET_ID_PATTERN.
    After: Returns (True, [ids]) when at least one commit exists in either
        repo (ids possibly empty when no subject names a ticket), or
        (False, []) when neither repo produced a commit or git failed in both.
    """
    found = False
    seen: dict[str, None] = {}
    for root in (motor_root, project_root):
        root_found, root_ids = _productive_commits_and_ids(root, window_start)
        if root_found:
            found = True
        for match in root_ids:
            if match not in seen:
                seen[match] = None
    return found, list(seen.keys())


def _check_bus_vacio(
    project_root: Path,
    window_start: datetime | None,
    *,
    events_empty: bool = False,
) -> str:
    """Check for BUS VACIO: productive commits but 0 events.

    WOT-2026-040e. Returns 'FAIL' if commits exist but the bus has no events
    (productive work not certified), 'WARN' if no commits exist (maintenance
    session, legitimate).

    WOT-2026-067y. ``events_empty`` only matters when there ARE productive
    commits to certify: a session with commits and zero bus events used to
    FAIL unconditionally. Now that case PASSes instead -- ``tickets: none``
    is a legitimate outcome (planning-only session), not a certification
    failure. A session with NO commits and events_empty stays WARN exactly
    as before (maintenance session, nothing to certify either way) --
    events_empty never overrides the no-commits WARN, only the
    has-commits FAIL.
    """
    try:
        from runtime.motor_link import resolve_motor_root as _rmr

        mr = _rmr(project_root)
        if mr is not None:
            has_commits, _harvested = _has_productive_commits(
                project_root, mr, window_start
            )
            if has_commits:
                return "PASS" if events_empty else "FAIL"
    except ImportError:
        pass
    return "WARN"


def _execution_log_frozen(project_root: Path, window_start: datetime | None) -> str:
    """Segunda superficie de proyeccion congelada (WOT-2026-040e ampliado).

    El BUS VACIO no es la unica superficie que se congela: `execution_log.md`
    del destino puede quedar anclado a un vuelo anterior mientras el bus pesa
    0 bytes y la cola avanza. Medido 2026-08-07: aqui estaba congelado en
    `WOT-2026-041c` (mtime 2026-07-30) con 18 tickets archivados despues.

    Before: project_root es el destino; window_start puede ser None.
    During: lee `execution_log.md`; extrae el vuelo (`# Execution Log -- VUELO
    <X>`) y la fecha; considera congelado si el archivo existe y su mtime es
    ANTERIOR a `window_start` (un log que no registro esta sesion no puede
    sostener el cierre de esta sesion).
    After: devuelve un string de detalle (vacio si no hay congelamiento
    medible). NUNCA cambia el veredicto del BUS VACIO: amplia el diagnostico,
    no la politica.
    """
    elog = project_root / ".agent" / "collaboration" / "execution_log.md"
    if not elog.exists():
        return ""
    try:
        mtime = datetime.fromtimestamp(elog.stat().st_mtime)
        content = elog.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    vuelo = ""
    m = re.search(r"VUELO\s+([A-Za-z0-9_\-]+)", content)
    if m:
        vuelo = m.group(1)
    # Sin ventana no hay base para atribuir el log a esta sesion: un log con
    # vuelo nuevo y mtime reciente es legítimo (anti-falso-positivo). La senal
    # fiable de congelamiento es temporal (mtime anterior a la ventana), que
    # es exactamente el caso medido (mtime 2026-07-30 con 18 tickets despues).
    if window_start is None:
        return ""
    mtime_aware = mtime.astimezone()
    if mtime_aware >= window_start.astimezone():
        return ""
    detail = (
        f"execution_log.md congelado (mtime {mtime.isoformat(timespec='seconds')}"
        f" anterior a la ventana"
    )
    if vuelo:
        detail += f", vuelo '{vuelo}'"
    return detail + ")"


def _resolve_tickets_detail(
    ticket_src: str,
    ticket_ids: list[str],
    *,
    status: str,
    stale: bool,
    project_root: Path,
    window_start: datetime | None,
) -> str:
    """Detalle del paso resolve_tickets, con la ampliacion 040e.

    Before: veredicto (status/stale) y tickets ya resueltos.
    During: compone la cadena base (source + tickets) y, cuando el paso cae en
    BUS VACIO (FAIL sin rechazo stale), anexa la medicion de la SEGUNDA
    superficie de proyeccion (`execution_log.md` congelado). No cambia el
    veredicto: solo lo documenta (WOT-2026-040e ampliado).
    After: cadena de detalle final para el StepResult.
    """
    detail = f"Source: {ticket_src}. Tickets: {ticket_ids or 'none'}"
    if status == "FAIL" and not stale:
        frozen = _execution_log_frozen(project_root, window_start)
        if frozen:
            detail += f" {frozen}"
    return detail


def _normalize_numbered_flt_heading(content: str) -> str:
    """Normalize only numbered ``Files Likely Touched`` headings.

    Before: ``content`` is the text of one ticket contract surface.
    During: replaces an exact ``## <number>[.] Files Likely Touched`` line with
        the canonical unnumbered heading required by ``scope_gate``. Other
        headings, including prose that merely contains the phrase, are kept.
    After: returns content suitable for the canonical FLT parser.
    """
    return re.sub(
        r"^##[ \t]+\d+\.?[ \t]+Files Likely Touched[ \t]*$",
        "## Files Likely Touched",
        content,
        flags=re.MULTILINE,
    )


def _import_scope_gate_for_closeout():
    """Import ``scope_gate`` from the resolved motor package tree.

    Before: the closeout module is executing from the motor package.
    During: adds the motor ``.agent`` directory to ``sys.path`` when needed and
        imports the canonical scope gate.
    After: returns the imported scope gate module or propagates its import
        failure to the caller's fail-closed handling.
    """
    agent_dir = _MOTOR_ROOT_BOOTSTRAP / ".agent"
    if str(agent_dir) not in sys.path:
        sys.path.insert(0, str(agent_dir))
    import scope_gate as _sg

    return _sg


def _decision_record_flt_paths(
    project_root: Path,
    motor_root: Path | None,
    ticket_id: str,
) -> tuple[set[str], str | None]:
    """Resolve the union of a ticket's FLT paths across motor and destino.

    Before: ``project_root`` is the destino root; ``motor_root`` is the
        resolved motor root or ``None``; the ticket may have several contract
        surfaces.
    During: reads ``_root_authority_surfaces`` for each distinct root, ignores
        ``backlog.md``, filters each surface through
        ``_surface_text_for_ticket``, normalizes numbered headings, and calls
        the canonical ``scope_gate.parse_flt_raw_paths(..., target="all")``.
    After: returns the deduplicated raw path union and an error detail, if the
        parser cannot be imported or a surface cannot be parsed.
    """
    roots: list[Path] = [project_root]
    if motor_root is not None:
        try:
            same_root = motor_root.resolve() == project_root.resolve()
        except OSError:
            same_root = motor_root == project_root
        if not same_root:
            roots.append(motor_root)

    try:
        scope_gate = _import_scope_gate_for_closeout()
    except (ImportError, OSError) as exc:
        return set(), f"FLT no resoluble: no se pudo importar scope_gate ({exc})"

    paths: set[str] = set()
    try:
        for root in roots:
            for surface in _root_authority_surfaces(root, ticket_id):
                if surface.name == "backlog.md":
                    continue
                content = _surface_text_for_ticket(surface, ticket_id)
                if content is None:
                    continue
                normalized = _normalize_numbered_flt_heading(content)
                paths |= scope_gate.parse_flt_raw_paths(normalized, target="all")
    except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
        return set(), f"FLT no resoluble: error al parsear superficies ({exc})"
    return paths, None


def _git_log_paths_for_decision_record(
    repo: Path,
    paths: set[str],
) -> tuple[set[str] | None, str | None]:
    """Find commits reachable from HEAD that touch any FLT path.

    Before: ``repo`` is a git root and ``paths`` contains normalized FLT paths.
    During: runs the read-only ``git log HEAD`` path query and captures its
        return code, timeout, or operating-system failure.
    After: returns commit hashes with no error, or ``(None, detail)`` when the
        query cannot prove its result.
    """
    if not paths:
        return set(), None
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "log", "HEAD", "--pretty=%H", "--", *sorted(paths)],  # noqa: S607
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None, "consulta FLT expirada"
    except OSError as exc:
        return None, f"consulta FLT no ejecutable: {exc}"
    if result.returncode != 0:
        return None, f"consulta FLT fallo con rc={result.returncode}"
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}, None


def _git_log_ticket_for_decision_record(
    repo: Path,
    ticket_id: str,
) -> tuple[set[str] | None, str | None]:
    """Confirm ticket absence with the independent all-refs git query.

    Before: ``repo`` is a git root and ``ticket_id`` is the complete ID.
    During: runs the independent ``git log --all --fixed-strings`` query and
        records non-zero, timeout, and operating-system failures.
    After: returns matching commit hashes with no error, or ``(None, detail)``
        when absence cannot be proven.
    """
    try:
        result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "log",
                "--all",
                "--fixed-strings",
                f"--grep={ticket_id}",
                "--pretty=%H",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None, "confirmacion de cita expirada"
    except OSError as exc:
        return None, f"confirmacion de cita no ejecutable: {exc}"
    if result.returncode != 0:
        return None, f"confirmacion de cita fallo con rc={result.returncode}"
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}, None


def _step_write_decision_records(  # noqa: C901
    project_root: Path, ticket_ids: list[str]
) -> StepResult | None:
    """Write and commit decision records for tickets without commits.

    WOT-2026-040w. Wires write_decision_record (check_handoff_committed.py)
    into the closeout flow. When a flight stops without producing code, the
    closeout writes a decision record and commits it so the handoff committed
    check (prepush) finds a commit and passes.

    The first commit query is PER TICKET (``git log --all --grep=<ticket_id>``,
    via ``_signal_commits``), not per repo. When it finds no citation, the
    step first checks ``git log HEAD --pretty=%H -- <FLT paths>`` in every
    distinct repo. A commit touching the FLT without the ticket citation is
    treated as productive work in limbo: no record is invented and a WARN is
    returned. Only when that check is empty does the step independently confirm
    absence with ``git log --all --fixed-strings --grep=<ticket_id> --pretty=%H``
    before writing the STOPPED record.

    PROXY BIAS, MEASURED AND DECLARED: ``_signal_commits`` greps the whole
    commit MESSAGE while the barrier greps only the SUBJECT, so a commit that
    merely mentions the ticket in its body counts as landed here. Measured
    2026-08-13 over the three G1 tickets: identical verdicts by both routes;
    the only divergence was one commit naming WOT-2026-040e in its body. The
    bias therefore points at SKIP -- it can see commits that are not there,
    never miss ones that are. That is the conservative direction: a false SKIP
    omits a record, a false WRITE would commit a spurious one. The previous
    repo-wide query had this same bias at its maximum (SKIP always).

    Before: ticket_ids is non-empty, project_root is a git working tree.
    During: For each ticket, searches motor and destino for a commit naming it,
        then checks the FLT from ticket surfaces against commits reachable from
        HEAD. The FLT is parsed canonically from the contract surfaces, with a
        numbered heading normalized only when the complete line matches. The
        independent absence confirmation uses ``--all``. ``--fixed-strings``
        also matches an id that is a prefix of another id (for example 254
        matches 254b); this can omit a record but can never invent one.
    After: The working tree has decision records committed for stopped tickets,
        or the returned WARN identifies every ticket whose absence was not
        safely proven. A clean run returns ``None``.

    Limit: ``assert_ticket_commit_visible`` in ``pre_handoff_guard`` scans
        subjects of the last 20 commits and ``origin/main..HEAD`` in the
        delivery repo for code/mixed tickets. Without ``origin/main``, the last
        20 are measured and the unpublished range is explicitly unavailable;
        any git failure blocks. If a repo_destino commit touches the FLT without
        citing the id, this step writes no record and a later handoff can report
        ``no_visible_commit``. The FLT is deliberately not expanded to hide
        that limitation.
    """
    try:
        from scripts.check_handoff_committed import write_decision_record
    except ImportError:
        return

    try:
        from runtime.motor_link import resolve_motor_root as _rmr

        mr = _rmr(project_root)
    except ImportError:
        mr = None

    try:
        from scripts.backlog_reconcile import _signal_commits
    except ImportError:
        return

    repos = [r for r in (mr, project_root) if r is not None]
    warning_details: list[str] = []

    for ticket_id in ticket_ids:
        if any(_signal_commits(ticket_id, repo) for repo in repos):
            continue
        reasons: list[str] = []
        if mr is None:
            reasons.append("motor no resoluble")

        flt_paths, flt_error = _decision_record_flt_paths(project_root, mr, ticket_id)
        if flt_error:
            reasons.append(flt_error)
        elif not flt_paths:
            reasons.append("FLT no resuelto")
        else:
            touching_commits: set[str] = set()
            query_error: str | None = None
            for repo in repos:
                commits, error = _git_log_paths_for_decision_record(repo, flt_paths)
                if error:
                    query_error = error
                    break
                touching_commits |= commits or set()
            if query_error:
                reasons.append(query_error)
                warning_details.append(f"{ticket_id}: {'; '.join(reasons)}")
                continue
            if touching_commits:
                reasons.append(
                    "commits que tocan el FLT sin citar el id: "
                    + ", ".join(sorted(touching_commits))
                )
                warning_details.append(f"{ticket_id}: {'; '.join(reasons)}")
                continue

        confirmation_error: str | None = None
        confirmed_commits: set[str] = set()
        for repo in repos:
            commits, error = _git_log_ticket_for_decision_record(repo, ticket_id)
            if error:
                confirmation_error = error
                break
            confirmed_commits |= commits or set()
        if confirmation_error:
            reasons.append(confirmation_error)
            warning_details.append(f"{ticket_id}: {'; '.join(reasons)}")
            continue
        if confirmed_commits:
            continue
        try:
            write_decision_record(
                worktree=project_root,
                ticket=ticket_id,
                state="STOPPED",
                cause_type="UNCLASSIFIED",
                summary="Flight stopped without code commits (session closeout)",
                evidence=["closeout: no commits found for resolved ticket"],
            )
            subprocess.run(  # noqa: S603
                ["git", "add", "--", f".flight-decision/{ticket_id}.json"],  # noqa: S607
                cwd=project_root,
                capture_output=True,
                timeout=30,
            )
            subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "git",
                    "commit",
                    "-m",
                    f"{ticket_id}: decision record (flight stopped)",
                ],
                cwd=project_root,
                capture_output=True,
                timeout=30,
            )
        except Exception:  # noqa: S110
            pass

        if reasons:
            warning_details.append(f"{ticket_id}: {'; '.join(reasons)}")

    if warning_details:
        return StepResult(
            name="decision_records",
            status="WARN",
            detail=" | ".join(warning_details),
        )
    return None


def _detect_tickets_in_window(
    events: list[dict[str, Any]],
    window_start: datetime | None,
) -> list[str]:
    """Detect ticket IDs from events within the session window.

    Before: events is sorted by sequence_number.
    During: Filters events with timestamp >= window_start, extracts unique ticket_ids.
    After: Returns deduplicated list of ticket IDs in first-seen order.
    """
    if window_start is None:
        # No window: return all ticket IDs
        seen: dict[str, None] = {}
        for ev in events:
            tid = ev.get("ticket_id", "")
            if tid and tid not in seen:
                seen[tid] = None
        return list(seen.keys())

    seen = {}
    for ev in events:
        ts_str = ev.get("timestamp", "")
        dt = _parse_timestamp(ts_str)
        if dt is None:
            continue
        # Ensure both datetimes are comparable (both naive or both aware)
        comparable_start = window_start
        if dt.tzinfo is not None and comparable_start.tzinfo is None:
            comparable_start = comparable_start.replace(tzinfo=timezone.utc)
        elif dt.tzinfo is None and comparable_start.tzinfo is not None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt >= comparable_start:
            tid = ev.get("ticket_id", "")
            if tid and tid not in seen:
                seen[tid] = None
    return list(seen.keys())


def _resolve_active_ticket(project_root: Path) -> str | None:
    """Resolve the active ticket ID from work_plan.md.

    Before: work_plan.md must exist.
    During: Searches for the canonical '- **ID:** WOT-YYYY-NNNx' pattern
            (legacy WP-/WT- still accepted).
    After: Returns ticket ID string or None.
    """
    ticket_id = _read_plan_ticket_id(project_root)
    if ticket_id is None:
        return None
    try:
        content = (project_root / WORK_PLAN_REL).read_text(encoding="utf-8")
    except OSError:
        return ticket_id
    body, marks = _work_plan_body_and_marks(content)
    digest = _work_plan_sha(body)
    if any(_work_plan_marker_matches(mark, ticket_id, digest) for mark in marks):
        return None
    return ticket_id


def _read_plan_ticket_id(project_root: Path) -> str | None:
    """Read the plan ID without interpreting certification marks.

    Before: ``project_root`` points to a destination containing the optional
        ``work_plan.md``.
    During: Read the plan as UTF-8 and search the first canonical ``**ID:**``
        line using the shared ticket-ID expression.
    After: Return the ticket ID, or ``None`` when the plan is absent, unreadable
        by operating-system error, or has no canonical ID. Decode errors pass
        through so malformed UTF-8 remains observable.
    """
    wp_path = project_root / WORK_PLAN_REL
    if not wp_path.exists():
        return None
    try:
        content = wp_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = WORK_PLAN_ID_RE.search(content)
    return match.group(1) if match else None


def _split_work_plan_lines(content: str) -> list[tuple[str, str]]:
    """Split plan text while retaining each line's original line ending.

    Before: ``content`` is decoded plan text.
    During: Split on CRLF, CR, and LF without using ``str.splitlines``.
    After: Return ``(line_without_ending, ending)`` pairs, including a final
        empty pair when the text ends in a line ending.
    """
    lines: list[tuple[str, str]] = []
    start = 0
    for match in _WORK_PLAN_LINE_BREAK_RE.finditer(content):
        lines.append((content[start : match.start()], match.group(0)))
        start = match.end()
    lines.append((content[start:], ""))
    return lines


def _work_plan_body_and_marks(content: str) -> tuple[str, list[str]]:
    """Normalize plan lines for hashing and collect every certification mark.

    Before: ``content`` is the complete decoded ``work_plan.md``.
    During: Remove every line beginning with the marker prefix, normalize all
        other line endings to LF, and retain marker contents without endings.
    After: Return ``(body, marks)`` where the body preserves whether the source
        had a final line ending and marks are returned in source order.
    """
    body_lines: list[str] = []
    marks: list[str] = []
    for line, _ending in _split_work_plan_lines(content):
        if line.startswith(WORK_PLAN_MARKER_PREFIX):
            marks.append(line)
        else:
            body_lines.append(line)
    return "\n".join(body_lines), marks


def _work_plan_sha(body: str) -> str:
    """Calculate the 12-hex certification digest for normalized plan text.

    Before: ``body`` is the plan text with certification lines removed and LF
        separators already normalized.
    During: Encode it as UTF-8 and hash it with SHA-256.
    After: Return the first twelve lowercase hexadecimal characters.
    """
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]


def _work_plan_marker_matches(marker: str, ticket_id: str, digest: str) -> bool:
    """Check the semantic ID and digest of a certification marker.

    Before: ``marker`` is a marker-prefix line without its line ending.
    During: Match the ticket and digest while accepting any text in parentheses.
    After: Return ``True`` only for a well-formed marker for this plan state.
    """
    pattern = (
        rf"{re.escape(WORK_PLAN_MARKER_PREFIX)}\s+{re.escape(ticket_id)}"
        rf"\s+sha256={re.escape(digest)}\s+\([^)]*\)"
    )
    return re.fullmatch(pattern, marker) is not None


def _insert_work_plan_marker(content: str, ticket_id: str, marker: str) -> bytes:
    """Build marked plan bytes while preserving all original line endings.

    Before: ``content`` is decoded plan text, ``ticket_id`` is its first ID,
        and ``marker`` is the new certification line without an ending.
    During: Remove all old marker lines and insert the new line after the line
        where the matching ID ends, using the surrounding line ending.
    After: Return UTF-8 bytes for the marked plan.
    """
    lines = _split_work_plan_lines(content)
    kept: list[tuple[str, str]] = []
    for line, ending in lines:
        if line.startswith(WORK_PLAN_MARKER_PREFIX):
            if not ending and kept:
                previous_line, previous_ending = kept[-1]
                if previous_ending:
                    kept[-1] = (previous_line, "")
            continue
        kept.append((line, ending))

    clean_content = "".join(line + ending for line, ending in kept)
    id_match = WORK_PLAN_ID_RE.search(clean_content)
    if id_match is None or id_match.group(1) != ticket_id:
        raise ValueError(f"Could not locate ID line for {ticket_id}")

    offset = 0
    id_line_index = 0
    for index, (line, ending) in enumerate(kept):
        line_end = offset + len(line)
        if id_match.end(1) <= line_end:
            id_line_index = index
            break
        offset = line_end + len(ending)

    id_line, id_ending = kept[id_line_index]
    if id_ending:
        kept.insert(id_line_index + 1, (marker, id_ending))
    else:
        line_ending = kept[id_line_index - 1][1] if id_line_index else "\n"
        kept[id_line_index] = (id_line, line_ending)
        kept.insert(id_line_index + 1, (marker, ""))
    return "".join(line + ending for line, ending in kept).encode("utf-8")


def _replace_work_plan_atomically(plan_path: Path, content: bytes) -> None:
    """Replace a work plan through a same-directory temporary file.

    Before: ``plan_path`` is the existing work plan and ``content`` is the
        complete replacement byte payload.
    During: Write a temporary sibling and replace the plan with ``os.replace``.
    After: The replacement is installed, or the temporary file is removed and
        the original write error is raised unchanged.
    """
    temporary_path = plan_path.with_name(f".{plan_path.name}.{os.getpid()}.tmp")
    try:
        temporary_path.write_bytes(content)
        os.replace(temporary_path, plan_path)
    except OSError:
        with suppress(OSError):
            temporary_path.unlink()
        raise


def _ticket_is_terminal(events: list[dict[str, Any]], ticket_id: str) -> bool:
    """Report whether the bus already recorded ``ticket_id`` as closed.

    WOT-2026-040e. Reuses the canonical close-timestamp scan rather than
    re-deriving "what counts as terminal": that set lives in one place
    (``TERMINAL_STATES``) and a second opinion about it is how the two views
    drift apart.

    Before: ``events`` is the parsed bus (possibly empty); ``ticket_id`` is a
        ticket string.
    During: Pure scan, no I/O.
    After: True when a STATE_CHANGED event moved that ticket into a terminal
        state. Never raises.
    """
    return bool(_get_ticket_close_timestamps(events, [ticket_id]))


def _ticket_is_archived_in_backlog(project_root: Path, ticket_id: str) -> bool:
    """True si ``_archive/backlog_done.md`` ya registra ``ticket_id`` como cerrado.

    WOT-2026-042f. Segunda fuente de evidencia junto al bus, no sustituta: el bus
    puede no haber visto NUNCA un ticket (vuelo en worktree que no escribe estado,
    o eventos ya archivados), y el historico del backlog es la superficie que el
    humano cierra a mano.

    Before: `project_root` es el `repo_destino`; `ticket_id` un id de ticket.
    During: delega el parseo en `check_backlog_contract._ticket_has_row`, que es
        LAYOUT-ROBUSTO (WOT-2026-023o: el id vive en cell[0] en el archive y en
        cell[1] en el backlog vivo, y el archive tiene dos secciones distintas).
        Reimplementar el parseo aqui seria un SEGUNDO lector del mismo dato --
        exactamente el defecto que WOT-2026-042a acaba de corregir en el
        controlador.
    After: retorna bool. Si el modulo no es importable o el fichero no existe,
        retorna False (fail-OPEN: sin evidencia NO se afirma cierre, y el guard
        del bus sigue corriendo detras).
    """
    try:
        # `scripts/` no esta en sys.path bajo pytest (el modulo solo inyecta
        # _MOTOR_ROOT), asi que se importa por su paquete completo. Medido: el
        # `from check_backlog_contract import ...` a secas funciona en CLI y
        # falla en la suite -- un fail-open silencioso que dejaba el guard inerte.
        from scripts.check_backlog_contract import _ticket_has_row
    except ImportError:
        return False

    archive = project_root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    return _ticket_has_row(ticket_id, archive)


STALE_WORK_PLAN_MARKER = "stale work_plan.md"
"""Prefijo del `source` cuando `_resolve_tickets` RECHAZO certificar.

WOT-2026-040e. Existe para que productor y consumidor compartan UN token en
vez de que el llamante re-escriba la prosa: una lista vacia tiene DOS
significados y solo uno debe bloquear el cierre.

  - `no tickets found`  -> sesion de mantenimiento legitima: no habia nada que
    certificar. NO bloquea (DoD (d), anti-falso-positivo).
  - `stale work_plan.md: ...` -> el guard se NEGO a certificar un ticket ajeno.
    Bloquea: un rechazo degradado a WARN sale con exit 0 y certifica CERO
    mientras la sesion entrega commits (medido 2026-08-06, cierre de
    WOT-2026-049c: `CLOSE_EXIT=0` con 7 commits sin certificar).
"""

CERTIFIED_BY_ARCHIVED_COMMIT_SRC = "certified by archived landed commit"
"""Source del paso `resolve_tickets` cuando certify_tickets_by_landed_commits
resolvio por la via de commits-de-la-ventana respaldados por fila archivada
aterrizada (WOT-2026-061c, modo dogfooding de commit directo: bus vacio por
diseno, H-C1)."""

_CERTIFIABLE_VERDICTS = ("OK", "OK_BY_SUBJECT")
"""Unicamente estos veredictos del guard de aterrizaje certifican cierre.
PENDING_GROUPED_PUSH / WARN / ERROR NO: son las mismas reglas canonicas que
aplica `agent_controller._ticket_landed_by_archived_commit` (WOT-2026-024q);
una segunda opinion sobre "que cuenta como aterrizado" es como dos lectores
driftian."""


def _harvest_window_commits_by_root(
    project_root: Path,
    motor_root: Path | None,
    window_start: datetime | None,
) -> tuple[dict[str, list[str]], dict[str, str], list[str]]:
    """Harvest productive commits PER ROOT: ids per root, origin map, order.

    WOT-2026-061c. `_has_productive_commits` merges both repos into one verdict;
    certification needs the origin of each candidate to resolve the audit root
    POR ORIGEN DE LA FILA (same defect class that WOT-2026-054e fixes in
    agent_controller: auditing a motor sha against the destino repo answers with
    the wrong tree). This delegates the whole per-repo scan to
    `_productive_commits_and_ids`, which `_has_productive_commits` itself now
    calls -- harvest and BUS-VACIO gate run the SAME code path, so they cannot
    drift.

    Before: project_root is the destino; motor_root may be None; window may be
        None (then every reachable commit counts, same semantics as the bool).
    During: read-only `git log` per root through the shared helper.
    After: returns ({root_label: [ticket_id]}, {ticket_id: root_label},
        [ticket_id in first-seen motor-first order]). When the motor is
        unresolvable only the destino is scanned, so the harvest never shrinks
        silently. Never raises.
    """
    roots: dict[str, Path] = {"destino": project_root}
    if motor_root is not None:
        roots = {"motor": motor_root, "destino": project_root}

    per_root: dict[str, list[str]] = {}
    origin_of: dict[str, str] = {}
    order: list[str] = []
    for label, root in roots.items():
        found, ids = _productive_commits_and_ids(root, window_start)
        per_root[label] = ids if found else []
        for tid in per_root[label]:
            if tid not in origin_of:
                origin_of[tid] = label
                order.append(tid)
    return per_root, origin_of, order


def _read_root_archive_content(root: Path) -> str:
    """Content of `<root>/.agent/collaboration/_archive/backlog_done.md` or ''."""
    archive = root / BACKLOG_ARCHIVE_REL
    try:
        return archive.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""


def _candidate_archived_pairs(
    cand: str,
    roots: dict[str, Path],
    skip_motor: bool,
) -> list[tuple[str, str]]:
    """(id, sha) pairs citing candidate `cand` in any root's archived backlog.

    Queried PER CANDIDATE only: the archive is never swept to invent
    candidates (WOT-2026-061c direction of inference).
    """
    try:
        from scripts.check_backlog_commits_landed import parse_archived_commits
    except ImportError:
        return []
    pairs: list[tuple[str, str]] = []
    for label, root in roots.items():
        if skip_motor and label == "motor":
            # placeholder slot: the destino root is scanned under its own
            # label; do not parse the same archive twice.
            continue
        content = _read_root_archive_content(root)
        if not content:
            continue
        pairs.extend(
            (tid, sha) for tid, sha in parse_archived_commits(content) if tid == cand
        )
    return pairs


def certify_tickets_by_landed_commits(
    project_root: Path,
    motor_root: Path | None,
    window_start: datetime | None,
) -> list[str]:
    """Second certification path: this session's window commits backed by an
    archived row whose cited shas LANDED.

    WOT-2026-061c (H-C1). In direct-commit dogfooding the bus stays empty by
    design, `resolve_tickets` finds nothing and `_check_bus_vacio` blocks the
    close even though the backlog rows were already archived with
    `commit:<sha>` evidence. This path certifies EXACTLY those tickets, with the
    inference direction load-bearing:

        CORRECTO:  commits productivos en VENTANA -> buscar su respaldo archivado
        PROHIBIDO: barrer _archive/backlog_done.md -> tomar shas ancestros -> certificar

    The candidate ids come ONLY from `_harvest_window_commits_by_root`, which
    shares its scan with `_has_productive_commits` -- the very window scan
    `_check_bus_vacio` relies on; the archive is queried about those candidates,
    never swept to invent them. Inverting it would certify another session's
    last archived row over hand-editable plaintext -- the exact false green
    WOT-2026-040e / WOT-2026-042f exist to close.

    The root is resolved POR ORIGEN: a candidate harvested from motor commits is
    audited with the motor repo as home; one from destino commits, with the
    destino. Only `_CERTIFIABLE_VERDICTS` certify (canonical rules of
    WOT-2026-024q). Fail-closed at every seam: any error yields no
    certification for that ticket.

    Before: project_root is the destino; motor_root may be None.
    During: read-only git (merge-base/cat-file/log inside the landed-guard
        module) and reads of each root's archive. Mutates nothing.
    After: returns certifying ticket ids in harvest order (deduplicated). Empty
        list when there are no candidates, no archived rows, or no landing.
    """
    _per_root, origin_of, candidates = _harvest_window_commits_by_root(
        project_root, motor_root, window_start
    )
    if not candidates:
        return []

    try:
        from scripts.check_backlog_commits_landed import audit
    except ImportError:
        return []

    roots: dict[str, Path] = {"motor": project_root, "destino": project_root}
    if motor_root is not None:
        roots["motor"] = motor_root
    skip_motor = motor_root is None

    certified: list[str] = []
    for cand in candidates:
        home_label = origin_of[cand]
        home = roots[home_label]
        other = roots["destino" if home_label == "motor" else "motor"]
        pairs = _candidate_archived_pairs(cand, roots, skip_motor)
        if not pairs:
            continue
        try:
            results = audit(pairs, "origin/main", home, other_repo=other)
        except OSError:
            # fail-closed: an unrunnable git/object read certifies nothing.
            continue
        if results and all(r["verdict"] in _CERTIFIABLE_VERDICTS for r in results):
            certified.append(cand)
    return certified


def _resolve_tickets(
    project_root: Path,
    explicit_tickets: list[str] | None,
) -> tuple[list[str], str]:
    """Resolve tickets to audit using the priority chain.

    Before: project_root is valid, explicit_tickets may be None/empty.
    During: Priority: explicit CLI > detected in window > active from work_plan
        > certified by archived landed commit (WOT-2026-061c).
        The work_plan fallback is guarded (WOT-2026-040e): if the bus already
        recorded that ticket in a terminal state, work_plan.md is stale and the
        ticket belongs to an earlier session, so it is refused rather than
        certified. A refusal is marked with `STALE_WORK_PLAN_MARKER` so the
        caller can tell it apart from an empty-but-legitimate resolution.
    After: Returns (ticket_list, source_description). An empty list with a
        "stale" source means the caller must not treat the close as scoped.
    """
    if explicit_tickets:
        return explicit_tickets, "explicit from CLI"

    events = _read_events(project_root)
    window_start, _window_src = _resolve_session_window(project_root)
    detected = _detect_tickets_in_window(events, window_start)

    if detected:
        return detected, "detected in session window"

    active = _resolve_active_ticket(project_root)
    if active:
        # WOT-2026-042f: el BACKLOG tambien es evidencia. El guard de abajo
        # (040e) solo pregunta al BUS, y en la TERCERA ocurrencia del mismo
        # incidente (medida 2026-07-27) el bus no tenia UN SOLO evento de
        # WOT-2026-026k -- ni vivo ni archivado -- asi que respondia "no
        # terminal" y el fallback certificaba un ticket cerrado el 21-jul.
        # Reconciliar el bus NO lo arreglo: la fuente que SI lo sabia era
        # `_archive/backlog_done.md`. Se consulta ANTES del bus porque es la
        # superficie que el humano cierra a mano y la que sobrevive al
        # archivado de eventos.
        if _ticket_is_archived_in_backlog(project_root, active):
            return [], (
                f"{STALE_WORK_PLAN_MARKER}: it points at {active}, which "
                "_archive/backlog_done.md already records as closed. This "
                "session produced no events of its own, so there is nothing to "
                "certify. Pass --ticket explicitly if you know what this "
                "session closed."
            )
        # WOT-2026-040e: measured twice (2026-07-23, 2026-07-25), both times
        # resolving to the same already-closed WOT-2026-026k. A flight ran in a
        # worktree without writing state, the window came up empty, and the
        # closeout certified seventeen green steps for another session's ticket.
        # Trusting work_plan.md is the bug; the bus is the evidence.
        if _ticket_is_terminal(events, active):
            return [], (
                f"{STALE_WORK_PLAN_MARKER}: it points at {active}, which the event bus "
                "already recorded as closed. This session produced no events of "
                "its own, so there is nothing to certify. Pass --ticket "
                "explicitly if you know what this session closed."
            )
        return [active], "fallback from work_plan.md active ticket"

    # WOT-2026-061c (H-C1): fourth, NON-contradicting source. With no events and
    # no active ticket, a direct-commit session certifies the tickets whose
    # WINDOW commits are backed by an archived row whose shas landed. The
    # direction of inference is load-bearing: candidates come from
    # `_has_productive_commits`-style window harvest (via the shared per-root
    # scan), never from a sweep of the archive (that would certify another
    # session's last archived row). A ticket with productive commits and no
    # archived backing still lands in `_check_bus_vacio` -> FAIL: the
    # fail-closed is untouched.
    try:
        from runtime.motor_link import resolve_motor_root as _rmr

        motor_root = _rmr(project_root)
    except ImportError:
        motor_root = None
    _has_any, _window_ids = _has_productive_commits(
        project_root, motor_root or project_root, window_start
    )
    if not _has_any:
        # Nothing productive in the window: nothing this path could certify,
        # and a maintenance session must keep resolving [] WITHOUT the
        # stale marker so `_check_bus_vacio` answers WARN, not FAIL.
        return [], "no tickets found"
    certified = certify_tickets_by_landed_commits(
        project_root, motor_root, window_start
    )
    if certified:
        return certified, f"{CERTIFIED_BY_ARCHIVED_COMMIT_SRC} (window harvest)"

    return [], "no tickets found"


def _get_ticket_close_timestamps(
    events: list[dict[str, Any]],
    ticket_ids: list[str],
) -> dict[str, str]:
    """Get the close timestamp for each ticket from terminal state changes."""
    return _get_ticket_close_timestamps_impl(
        events,
        ticket_ids,
        terminal_states=TERMINAL_STATES,
    )


def _check_portability(project_root: Path) -> StepResult:
    """Check for absolute workspace paths in portable files."""
    return _check_portability_impl(
        project_root,
        portability_scan_dirs=PORTABILITY_SCAN_DIRS,
        portability_scan_extra=PORTABILITY_SCAN_EXTRA,
        portability_scan_globs=PORTABILITY_SCAN_GLOBS,
        step_result_cls=StepResult,
    )


def _check_versioned_filenames(motor_root: Path) -> StepResult:
    """Check versioned filenames for embedded ticket IDs."""
    return _check_versioned_filenames_impl(
        motor_root,
        subprocess_run=subprocess.run,
        step_result_cls=StepResult,
        ticket_id_filename_re=TICKET_ID_FILENAME_RE,
    )


def _emit_session_close_recorded(
    project_root: Path,
    window_start: datetime | None,
    overall_status: str,
) -> StepResult:
    """Emit one SESSION_CLOSE_RECORDED event per ticket found in window commits.

    WOT-2026-058j. Today the closeout writes NO bus events (0 hits of ``.emit``
    in this module), so a session that delivered commits via direct commit but
    emitted nothing leaves the NEXT session's detection window empty: the
    fallback resolves the stale work_plan and the guard refuses to certify.
    This step closes the producer gap by harvesting ticket IDs from the commit
    subjects the window already searches -- the SAME ``git log --since`` source
    the BUS VACIO check uses -- and emitting one non-transitional event per ID.

    Fire-and-forget by design: if the bus raises, the failure is recorded as a
    non-blocking WARN and the close continues. Emission is observability, not a
    gate -- making it fail-fast would let a bus failure block a close that
    already passed all its real gates.

    Before: the close report was already generated; ``overall_status != "FAIL"``
        (a red close leaves no closure signal); ``window_start`` is the session
        window from ``_resolve_session_window``.
    During: resolves the motor, runs ``git log`` in motor and destino (same
        source as ``_has_productive_commits``), extracts ticket IDs from commit
        subjects, and appends one SESSION_CLOSE_RECORDED event per unique ID
        to ``events.jsonl`` with actor SUPERVISOR and payload
        ``{"ticket_id", "source": "direct_commit", "closeout_status"}``.
    After: returns a StepResult; PASS when at least one event was written,
        WARN when nothing could be emitted (unresolvable motor or bus error),
        SKIP when there is no window. Never raises. Nothing is written when
        ``window_start`` is None: without a window there is nothing to
        describe, and harvesting the whole history would flood the bus with
        signals for every past ticket.
    """
    if window_start is None:
        return StepResult(
            name="session_close_recorded",
            status="SKIP",
            detail="no session window; nothing to signal",
        )

    try:
        from runtime.motor_link import resolve_motor_root as _rmr

        motor_root = _rmr(project_root)
    except ImportError:
        motor_root = None
    if motor_root is None:
        return StepResult(
            name="session_close_recorded",
            status="WARN",
            detail="motor_root not resolvable; no close signal emitted",
        )

    _has_commits, ticket_ids = _has_productive_commits(
        project_root, motor_root, window_start
    )
    if not ticket_ids:
        return StepResult(
            name="session_close_recorded",
            status="PASS",
            detail="no ticket IDs harvested from window commits",
        )

    try:
        from bus.event_bus import SESSION_CLOSE_RECORDED, EventBus

        events_dir = project_root / EVENTS_REL.parent
        bus = EventBus(events_dir)
        for ticket_id in ticket_ids:
            bus.emit(
                event_type=SESSION_CLOSE_RECORDED,
                ticket_id=ticket_id,
                actor="SUPERVISOR",
                payload={
                    "ticket_id": ticket_id,
                    "source": "direct_commit",
                    "closeout_status": overall_status,
                },
            )
    except Exception as exc:
        return StepResult(
            name="session_close_recorded",
            status="WARN",
            detail=f"close signal emission failed: {exc}",
        )

    return StepResult(
        name="session_close_recorded",
        status="PASS",
        detail=f"emitted SESSION_CLOSE_RECORDED for {ticket_ids}",
    )


def _generate_report(report: CloseoutReport, project_root: Path) -> Path:
    """Generate the session close report markdown file."""
    return _generate_report_impl(
        report,
        project_root,
        dry_run_report_rel=DRY_RUN_REPORT_REL,
        report_rel=REPORT_REL,
    )


def _step_prepush_check(
    project_root: Path, dry_run: bool, skip_gates: bool = False
) -> StepResult:
    """Run prepush_check.py as the blocking quality gate."""
    return _step_prepush_check_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
        skip_gates=skip_gates,
    )


def _step_roster_matches_acting_thread(
    project_root: Path,
    dry_run: bool,
    *,
    acting_thread: str | None = None,
    roster_path: str | None = None,
    registry_path: str | None = None,
    changes_log: str | None = None,
) -> StepResult:
    """Run check_roster_matches_acting_thread.py as a roster integrity gate."""
    return _step_roster_matches_acting_thread_impl(
        project_root,
        dry_run,
        acting_thread=acting_thread or "",
        roster_path=roster_path,
        registry_path=registry_path,
        changes_log=changes_log,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
    )


def _step_latido_alert_wiring(
    project_root: Path,
    dry_run: bool,
    *,
    roster_path: str | None = None,
    latido_files: list[str] | None = None,
) -> StepResult:
    """Run flight/check_latido_alert_wiring.py as a blocking latido wiring gate (153k)."""
    return _step_latido_alert_wiring_impl(
        project_root,
        dry_run,
        roster_path=roster_path,
        latido_files=latido_files,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
    )


def _step_latido_parity(
    project_root: Path,
    dry_run: bool,
    *,
    roster_path: str | None = None,
    latido_files: list[str] | None = None,
    parity_path: str | None = None,
) -> StepResult:
    """Run the non-blocking parity measurement beside the blocking wiring gate."""
    return _step_latido_parity_impl(
        project_root,
        dry_run,
        roster_path=roster_path,
        latido_files=latido_files,
        parity_path=parity_path,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
    )


def _step_hilo_failed_detector(
    project_root: Path,
    dry_run: bool,
    *,
    registry_path: str | None = None,
    roster_path: str | None = None,
) -> StepResult:
    """Run the failed-live-session detector as a blocking closeout gate."""
    return _step_hilo_failed_detector_impl(
        project_root,
        dry_run,
        registry_path=registry_path,
        roster_path=roster_path,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
    )


def _step_integration_receipts(project_root: Path, dry_run: bool) -> StepResult:
    """Require an integration receipt per loop target that is not declared debt (143a)."""
    return _step_integration_receipts_impl(
        project_root,
        dry_run,
        targets_path=project_root / LOOP_EXECUTION_TARGETS_REL,
        step_result_cls=StepResult,
    )


def _step_quota_index_drift(
    project_root: Path,
    dry_run: bool,
    *,
    roster_path: str | None = None,
) -> StepResult:
    """Run flight/check_quota_index_drift.py as a read-only, non-blocking check."""
    return _step_quota_index_drift_impl(
        project_root,
        dry_run,
        roster_path=roster_path,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
    )


def _step_verification_mode_off(motor_root: Path, dry_run: bool) -> StepResult:
    """Apaga el modo verificacion del Stop hook al cerrar la sesion (WOT-2026-044u).

    Por que existe: el centinela `.agent/runtime/verification_mode` vive en el MOTOR
    y hace que el Stop hook exija `[EVIDENCIA]`/`[HIPOTESIS]` en cierres que mutaron
    el repo. Si una sesion lo enciende y nadie lo apaga, la SIGUIENTE sesion hereda
    la barrera sin haberla pedido.

    NO ES BLOQUEANTE por diseno: es higiene de estado, no un gate. Un fallo aqui
    jamas debe tumbar un cierre; se reporta como WARN visible (no SKIP generico,
    que seria silencio) para que quede en el informe.

    Idempotente: si el centinela no existe, devuelve OK con detail explicito.
    """
    sentinel = motor_root / ".agent" / "runtime" / "verification_mode.json"
    if dry_run:
        estado = "presente" if sentinel.is_file() else "ausente"
        return StepResult(
            name="verification_mode_off",
            status="SKIP",
            detail=f"dry-run; centinela {estado}",
        )
    try:
        if not sentinel.is_file():
            return StepResult(
                name="verification_mode_off",
                status="PASS",
                detail="already off",
            )
        sentinel.unlink()
        return StepResult(
            name="verification_mode_off",
            status="PASS",
            detail=f"sentinel removed: {sentinel}",
        )
    except OSError as exc:
        return StepResult(
            name="verification_mode_off",
            status="WARN",
            detail=f"no se pudo apagar el modo verificacion: {exc}",
        )


def _step_local_audit(project_root: Path, dry_run: bool) -> StepResult:
    """Run local_audit.py as an informational snapshot."""
    return _step_local_audit_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _step_validate_ticket_prose(project_root: Path, dry_run: bool) -> StepResult:
    """Run validate_ticket_prose.py --json as an informational check."""
    return _step_validate_ticket_prose_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _step_session_observations(
    ticket_ids: list[str],
    project_root: Path,
    dry_run: bool,
    close_timestamps: dict[str, str],
) -> list[StepResult]:
    """Run session_close_observations.py once per resolved ticket."""
    return _step_session_observations_impl(
        project_root,
        dry_run,
        ticket_ids=ticket_ids,
        close_timestamps=close_timestamps,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
    )


def _step_memory_consolidate(project_root: Path, dry_run: bool) -> StepResult:
    """Run memory_consolidate.py --verbose --apply."""
    return _step_memory_consolidate_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        process_diagnostic_fn=_process_diagnostic,
        step_result_cls=StepResult,
    )


def _step_memory_health(project_root: Path) -> StepResult:
    """Measure memory health on the destination AND the motor (WOT-2026-089e)."""
    try:
        from runtime.motor_link import resolve_motor_root

        motor_root = resolve_motor_root(project_root)
    except ImportError:
        motor_root = None
    return _step_memory_health_impl(
        project_root,
        motor_root,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _step_archive_collaboration(project_root: Path, dry_run: bool) -> StepResult:
    """Run archive_collaboration_artifacts.py."""
    return _step_archive_collaboration_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _step_archive_arranques(project_root: Path, dry_run: bool) -> StepResult:
    """Run archive_arranques.py (WOT-2026-089p: renovacion periodica cableada)."""
    return _step_archive_arranques_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _step_purge_arranques_archive(project_root: Path, dry_run: bool) -> StepResult:
    """Run purge_arranques_archive.py (WOT-2026-089p: TTL de retencion)."""
    return _step_purge_arranques_archive_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _step_archive_execution_log(project_root: Path, dry_run: bool) -> StepResult:
    """Run archive_execution_log.py."""
    return _step_archive_execution_log_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _step_archive_event_bus(project_root: Path, dry_run: bool) -> StepResult:
    """Run archive_event_bus.py --all-terminal."""
    return _step_archive_event_bus_impl(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=StepResult,
    )


def _is_lock_alive(lock_path: Path) -> bool:
    """Check if a lock file is alive based on TTL and mtime."""
    return _rotation_is_lock_alive(
        lock_path,
        lock_ttl_minutes=LOCK_TTL_MINUTES,
    )


def _parse_review_queue(content: str) -> tuple[str, list[str], str | None]:
    """Parse review_queue.md into header, entries, and active ticket entry."""
    return _rotation_parse_review_queue(content)


def _step_rotate_review_queue(project_root: Path, dry_run: bool) -> StepResult:
    """Rotate review_queue.md: archive old entries, keep header + active + recent."""
    return _step_rotate_review_queue_impl(
        project_root,
        dry_run,
        builder_lock_rel=BUILDER_LOCK_REL,
        keep_entries=KEEP_ENTRIES,
        lock_ttl_minutes=LOCK_TTL_MINUTES,
        resolve_active_ticket_fn=_read_plan_ticket_id,
        review_queue_archive_dir_rel=REVIEW_QUEUE_ARCHIVE_DIR_REL,
        review_queue_rel=REVIEW_QUEUE_REL,
        size_warn_threshold=SIZE_WARN_THRESHOLD,
        step_result_cls=StepResult,
        supervisor_lock_rel=SUPERVISOR_LOCK_REL,
    )


def _step_rotate_kilo_logs(project_root: Path, dry_run: bool) -> StepResult:
    """Run rotate_kilo_logs.py (R13a: rotacion/purga de logs Kilo)."""
    return _step_rotate_kilo_logs_impl(
        project_root,
        dry_run,
        step_result_cls=StepResult,
    )


def _step_rotate_bitacora_vuelo(project_root: Path, dry_run: bool) -> StepResult:
    """Rotate BITACORA*.md files: archive old entries, keep recent (R13b)."""
    return _step_rotate_bitacora_vuelo_impl(
        project_root,
        dry_run,
        bitacora_archive_dir_rel=BITACORA_ARCHIVE_DIR_REL,
        bitacora_glob_pattern=BITACORA_GLOB_PATTERN,
        builder_lock_rel=BUILDER_LOCK_REL,
        keep_entries=BITACORA_KEEP_ENTRIES,
        lock_ttl_minutes=LOCK_TTL_MINUTES,
        size_warn_threshold=SIZE_WARN_THRESHOLD,
        step_result_cls=StepResult,
        supervisor_lock_rel=SUPERVISOR_LOCK_REL,
    )


def _step_rotate_kilo_logs_impl(
    project_root: Path,
    dry_run: bool,
    *,
    step_result_cls: type[StepResult],
) -> StepResult:
    """Execute kilo log rotation (R13a)."""
    return _step_rotate_kilo_logs_fn(
        project_root,
        dry_run,
        run_script_fn=_run_script,
        step_result_cls=step_result_cls,
    )


def _step_rotate_bitacora_vuelo_impl(
    project_root: Path,
    dry_run: bool,
    *,
    bitacora_archive_dir_rel: Path,
    bitacora_glob_pattern: str,
    builder_lock_rel: Path,
    keep_entries: int,
    lock_ttl_minutes: int,
    size_warn_threshold: int,
    step_result_cls: type[StepResult],
    supervisor_lock_rel: Path,
) -> StepResult:
    """Execute bitacora vuelo rotation (R13b)."""
    return _step_rotate_bitacora_vuelo_fn(
        project_root,
        dry_run,
        bitacora_archive_dir_rel=bitacora_archive_dir_rel,
        bitacora_glob_pattern=bitacora_glob_pattern,
        builder_lock_rel=builder_lock_rel,
        keep_entries=keep_entries,
        lock_ttl_minutes=lock_ttl_minutes,
        size_warn_threshold=size_warn_threshold,
        step_result_cls=step_result_cls,
        supervisor_lock_rel=supervisor_lock_rel,
    )


def _can_prove_close(
    ticket_id: str,
    events: list[dict[str, Any]],
) -> bool:
    """Compatibility wrapper for manager feedback archival tests/helpers."""
    return _archival_can_prove_close(ticket_id, events)


def _find_manager_feedback_files(collaboration_dir: Path) -> list[Path]:
    """Compatibility wrapper for manager feedback file discovery."""
    return _canonical_find_manager_feedback_files(collaboration_dir)


def _extract_ticket_id_from_feedback(filename: str) -> str | None:
    """Compatibility wrapper for manager feedback ticket parsing."""
    return _canonical_extract_ticket_id_from_feedback(
        filename,
        ticket_id_pattern=TICKET_ID_PATTERN,
    )


def _step_archive_manager_feedback(
    project_root: Path,
    dry_run: bool,
    events: list[dict[str, Any]],
) -> StepResult:
    """Archive manager_feedback_* files for tickets with proven close/approval."""
    return _step_archive_manager_feedback_impl(
        project_root,
        dry_run,
        events=events,
        manager_feedback_archive_dir_rel=MANAGER_FEEDBACK_ARCHIVE_DIR_REL,
        ticket_id_pattern=TICKET_ID_PATTERN,
        step_result_cls=StepResult,
    )


def _step_manifest_check(project_root: Path) -> StepResult:
    """Verify MANIFEST.distribute exists."""
    return _step_manifest_check_impl(
        project_root,
        False,
        step_result_cls=StepResult,
    )


def _step_cleanup_builder_session(project_root: Path, dry_run: bool) -> StepResult:
    """Remove builder_session.json if it exists."""
    return _step_cleanup_builder_session_impl(
        project_root,
        dry_run,
        step_result_cls=StepResult,
    )


def _step_git_clean(project_root: Path, dry_run: bool) -> StepResult:
    """Verify git status --short is clean (except expected runtime files)."""
    return _step_git_clean_impl(
        project_root,
        dry_run,
        subprocess_run=subprocess.run,
        step_result_cls=StepResult,
    )


def _step_mark_work_plan_certified(
    project_root: Path, report: CloseoutReport, dry_run: bool
) -> StepResult:
    """Annotate a closed work plan without changing its ID or status.

    Before: ``report`` contains all preceding closeout steps and ``project_root``
        is the destination root.
    During: Skip dry-runs, blocking failures, absent/live plans, and plans with
        no ID; otherwise atomically replace the plan with one current marker.
    After: Return PASS, SKIP, or non-blocking WARN. Failed reads and writes leave
        the original plan intact and never return a blocking result.
    """
    if dry_run:
        return StepResult(
            name="mark_work_plan_certified", status="SKIP", detail="Skipped in dry-run"
        )
    if report.overall_status == "FAIL":
        return StepResult(
            name="mark_work_plan_certified",
            status="SKIP",
            detail="Skipped because the closeout already has a blocking FAIL",
        )

    plan_path = project_root / WORK_PLAN_REL
    if not plan_path.exists():
        return StepResult(
            name="mark_work_plan_certified", status="SKIP", detail="No work_plan.md"
        )
    try:
        content = plan_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return StepResult(
            name="mark_work_plan_certified",
            status="WARN",
            detail=f"Could not read work_plan.md: {exc}",
        )

    match = WORK_PLAN_ID_RE.search(content)
    if match is None:
        return StepResult(
            name="mark_work_plan_certified",
            status="SKIP",
            detail="work_plan.md has no ticket ID",
        )
    ticket_id = match.group(1)
    try:
        events = _read_events(project_root)
        is_archived = _ticket_is_archived_in_backlog(project_root, ticket_id)
        is_terminal = _ticket_is_terminal(events, ticket_id)
    except (OSError, ValueError) as exc:
        return StepResult(
            name="mark_work_plan_certified",
            status="WARN",
            detail=f"Could not inspect close evidence for {ticket_id}: {exc}",
        )
    if not (is_archived or is_terminal):
        return StepResult(
            name="mark_work_plan_certified",
            status="SKIP",
            detail=f"work_plan.md remains live for {ticket_id}",
        )

    body, marks = _work_plan_body_and_marks(content)
    digest = _work_plan_sha(body)
    if len(marks) == 1 and _work_plan_marker_matches(marks[0], ticket_id, digest):
        return StepResult(
            name="mark_work_plan_certified",
            status="PASS",
            detail=f"work_plan.md already certified for {ticket_id}",
        )

    marker = (
        f"{WORK_PLAN_MARKER_PREFIX} {ticket_id} sha256={digest} "
        f"({datetime.now(timezone.utc).date().isoformat()})"
    )
    try:
        updated = _insert_work_plan_marker(content, ticket_id, marker)
        _replace_work_plan_atomically(plan_path, updated)
    except (OSError, ValueError) as exc:
        return StepResult(
            name="mark_work_plan_certified",
            status="WARN",
            detail=f"Could not write work_plan.md: {exc}",
        )
    return StepResult(
        name="mark_work_plan_certified",
        status="PASS",
        detail=f"Certified work_plan.md for {ticket_id}",
    )


# Puntuacion y comillas que la prosa real del backlog pega a un valor de
# `deliverable_type:` (`code,` x103, `documentation,` x19, `code;`, `code.`,
# `documentation\``, ...): se quitan de los dos extremos antes de comparar.
_DELIVERABLE_VALUE_STRIP = "`'\",.;:()*"


def _own_row_deliverable_type(line: str, ticket_id: str) -> str | None:
    """Strictest known ``deliverable_type`` of ``line`` if it is ``ticket_id``'s own row.

    Before: ``line`` is one raw line of a backlog surface.
    During: the line is an OWN row only if it is a table row whose raw cell 1
        or cell 2 is exactly ``ticket_id`` (the two real layouts:
        `| <ID> | ...` and `| <prioridad> | <ID> | ...`); a mention in the
        prose of another ticket's row is not. Every `deliverable_type:` token
        of the own row is cleaned of `_DELIVERABLE_VALUE_STRIP` and kept only
        if it fullmatches a key of `check_loop_execution.
        DEFAULT_MIN_DISTINCT_BACKENDS` (the barrier's own taxonomy). Only the
        punctuation glued to a token is normalized, against that EXISTING
        taxonomy: no new type is invented and an unknown value (`process`,
        `banana`) is still ignored -- deciding taxonomy remains a DEC. Side
        effect, declared: a dirty token (`documentation,`) used to miss the
        taxonomy and fall to the strict fallback; it now counts as its type.
        Scope differs from `_backlog_table_row_for_ticket` (WOT-2026-073d), which
        compares only `cells[2]`: this helper accepts cell 1 or 2 because ~186
        archived rows use the `| <ID> | ...` layout. Do not unify them without
        covering both layouts.
    After: returns the token with the highest minimum of distinct lenses (the
        strictest; prose that cites a laxer type cannot relax the row), or
        None if the line is not an own row or has no known token. Never raises:
        an import failure of the taxonomy yields None (caller falls back to
        `code`).
    """
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    cells = stripped.split("|")
    if not any(len(cells) > i and cells[i].strip() == ticket_id for i in (1, 2)):
        return None
    try:
        from scripts.check_loop_execution import DEFAULT_MIN_DISTINCT_BACKENDS
    except Exception:  # fail-closed: sin taxonomia, el llamador cae a code
        return None
    known = [
        token
        for token in (
            raw.strip(_DELIVERABLE_VALUE_STRIP).lower()
            for raw in DELIVERABLE_TYPE_RE.findall(line)
        )
        if token in DEFAULT_MIN_DISTINCT_BACKENDS
    ]
    if not known:
        return None
    return max(known, key=lambda token: DEFAULT_MIN_DISTINCT_BACKENDS[token])


def _resolve_deliverable_type_for_ticket_detailed(
    project_root: Path, ticket_id: str
) -> tuple[str, bool]:
    """Resolve ``deliverable_type`` for ``ticket_id``, distinguishing declared from guessed.

    WOT-2026-048w: the un-detailed resolver collapsed "found a row with an
    explicit ``deliverable_type:`` cell" and "no row found in THIS project_root
    (normal for a ticket whose backlog lives in another destino), fell back to
    the documented default" into the same bare string -- a consumer reading
    `"code"` cannot tell a declared fact from a guess. Measured
    (`scripts/session_closeout.py:715-718` pre-fix): any ticket without a row
    under `project_root` silently got `"code"`, indistinguishable from a
    ticket that genuinely declared `deliverable_type: code`.

    Before: ``project_root`` is the repo_destino; ``ticket_id`` is a resolved
        ticket string.
    During: Looks for the ticket's OWN row (`_own_row_deliverable_type`: ID
        cell, never a substring of the line) first in the live backlog
        (`.agent/collaboration/backlog.md`), then in the archive
        (`_archive/backlog_done.md`). Matching by substring let the live rows
        of 120b/120c, which cite "WOT-2026-120a" in prose, stamp 120a as
        `mixed` over its real archived `documentation` row (cierre del vuelo
        WOT-2026-120a, 2026-10-23).
    After: Returns ``(value, declared)``. ``declared=True`` means an own row
        with a known `deliverable_type:` token was found; ``declared=False``
        means the ticket has no own row in either file, its own rows carry no
        known `deliverable_type:` token, or the files cannot be read -- and
        ``value`` is the documented fallback `"code"` (the strictest alongside
        `mixed`). Never raises.
    """
    for rel in (BACKLOG_REL, BACKLOG_ARCHIVE_REL):
        path = project_root / rel
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in content.splitlines():
            dtype = _own_row_deliverable_type(line, ticket_id)
            if dtype is not None:
                return dtype, True
    # No own row found in either surface, or none declared a known type: fall
    # back to "code" (documented default per contract WOT-2026-045a), marked
    # undeclared so the caller can distinguish a guess from a fact.
    return "code", False


def _resolve_deliverable_type_for_ticket(project_root: Path, ticket_id: str) -> str:
    """Thin wrapper over ``_resolve_deliverable_type_for_ticket_detailed``.

    Preserved byte-for-byte for existing callers that only want the value
    (WOT-2026-048w: additive change, this wrapper's behavior is unchanged).
    """
    value, _declared = _resolve_deliverable_type_for_ticket_detailed(
        project_root, ticket_id
    )
    return value


# Trailers que DECLARAN la entrega de un ticket (git-trailer, `clave: valor` al
# final del cuerpo). Una mencion en prosa no es ninguno de estos.
# Separadores de `git log --format`: 0x1f entre campos, 0x1e entre registros.
# Ningun mensaje de commit los contiene, asi que el parseo no depende del cuerpo.
SEP_FIELD = chr(0x1F)
SEP_RECORD = chr(0x1E)
SEP_LINE = chr(0x0A)

# `refs` NO esta: en la semantica git/GitHub es REFERENCIA, no cierre, y
# aceptarlo reabriria la clase del bug que este fix cierra --un commit ajeno que
# referencia el ticket contaria como entrega-- solo que en forma mas estrecha
# (hallazgo glm-5.2).
_DELIVERY_TRAILERS = ("ticket", "closes", "fixes", "resolves")


def _delivers_ticket(subject: str, body: str, ticket_id: str) -> bool:
    """True si el commit ENTREGA `ticket_id` (subject o trailer), no si lo menciona.

    WOT-2026-066a. La frontera de palabra evita que `WOT-2026-999ab` cuente como
    entrega de `WOT-2026-999a`: `--fixed-strings` casa substrings.
    """
    # Frontera asimetrica a proposito: el lookBEHIND excluye `-` porque un id
    # va precedido de separadores normales, pero NUNCA es sufijo de otro id;
    # el lookAHEAD no puede excluir `-` porque el propio id lo contiene
    # (`WOT-2026-062d`). Se anade `_` al lookahead: `WOT-2026-062d_fix` es un
    # nombre de rama, no una entrega (hallazgo glm-5.2).
    pat = re.compile(rf"(?<![0-9A-Za-z-]){re.escape(ticket_id)}(?![0-9A-Za-z_])")
    if pat.search(subject):
        return True
    for line in body.splitlines():
        head, sep, rest = line.partition(":")
        if not sep:
            continue
        if head.strip().lower() in _DELIVERY_TRAILERS and pat.search(rest):
            return True
    return False


def _delivers_only_backlog_surfaces(root: Path, sha: str) -> bool:
    """True si el diff de `sha` toca SOLO superficies de gestion de backlog.

    WOT-2026-090w. Un commit candidato se EXCLUYE de la entrega si y solo si:
    el conjunto de rutas es NO VACIO y TODAS pertenecen a {BACKLOG_REL, BACKLOG_ARCHIVE_REL}.

    Conjunto VACIO (merge commit sin rutas, fallo de git) -> False (INCLUIR,
    conservador). Se usa `git show --name-only --format=<sha>` para obtener las
    rutas sin alterar el formato del git log principal.
    """
    backlog_set = {BACKLOG_REL.as_posix(), BACKLOG_ARCHIVE_REL.as_posix()}
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "show", "--name-only", "--format=", sha],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
        )
        if result.returncode != 0:
            return False  # git error -> no excluir (INCLUIR)
    except OSError:
        return False  # git no disponible -> no excluir (INCLUIR)
    # Parsear rutas (lineas no vacias), normalizar a POSIX
    # git imprime rutas con separador '/' incluso en Windows
    paths = {
        line.strip().rstrip("/").rstrip("\\")
        for line in result.stdout.splitlines()
        if line.strip()
    }
    if not paths:
        return False  # conjunto vacio -> INCLUIR (merge commit sin rutas)
    # Excluir SOLO si TODAS las rutas estan en el conjunto de backlog
    # Comparar en POSIX: las rutas de git ya vienen con '/',
    # pero normalizar por seguridad
    normalized = {p.split("\\")[-1] if "\\" in p else p for p in paths}
    return all(p in backlog_set for p in normalized)


def _shas_that_deliver(stdout: str, ticket_id: str) -> list[str]:
    """Filtra la salida de `git log --format=%H%x1f%s%x1f%b%x1e` por ENTREGA."""
    shas: list[str] = []
    for record in stdout.split(SEP_RECORD):
        if not record.strip():
            continue
        parts = record.strip(SEP_LINE).split(SEP_FIELD)
        if len(parts) < 2:
            continue
        sha, subject = parts[0].strip(), parts[1]
        body = parts[2] if len(parts) > 2 else ""
        # El sha se VALIDA antes de escribirlo: si un cuerpo contuviera 0x1e,
        # el fragmento posterior se parsearia como registro y texto libre
        # entraria en `targets.txt` como si fuera un sha, corrompiendo el
        # fichero que el guard consume (hallazgo glm-5.2). La garantia de que
        # ningun mensaje contiene los separadores es empirica, no estructural.
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
            continue
        if _delivers_ticket(subject, body, ticket_id):
            shas.append(sha)
    return shas


def _git_log_shas_for_ticket(
    motor_root: Path, ticket_id: str, since_args: list[str]
) -> tuple[list[str] | None, str]:
    """Devuelve los shas que ENTREGAN `ticket_id`, no los que lo mencionan.

    WOT-2026-045a (extraccion). WOT-2026-066a (membresia por entrega).

    El `--grep` de git busca en el mensaje COMPLETO, y eso confunde MENCION con
    ENTREGA. Medido 2026-09-04: `888e67c` entregaba `CTL-2026-027b` y mencionaba
    `WOT-2026-062d` una vez en su cuerpo; entro en el `targets.txt` de un vuelo
    ajeno como si lo entregara y bloqueo el cierre con 0/4 lentes. Su subject no
    lo mencionaba.

    Criterio de ENTREGA (uno de los dos basta):
      - el ticket aparece en el SUBJECT (`%s`), o
      - se declara en un TRAILER estructurado del cuerpo (`Ticket:`, `Closes:`,
        `Fixes:`, `Resolves:`). El trailer de referencia esta deliberadamente
        fuera: es referencia, no cierre (WOT-2026-066a). Sin esto, un fix
        subject-only romperia squash/fixup y las entregas que declaran su id en
        un trailer.

    Una mencion en PROSA del cuerpo NO es entrega.

    Ademas se exige frontera de palabra: `--fixed-strings` casa substrings, asi
    que `WOT-2026-999ab` arrastraba a `WOT-2026-999a`.

    Before: ``motor_root`` es un repo git resoluble; ``since_args`` es
        `["--since=<ISO>"]` o `[]` (ventana abierta).
    During: `git log --format=%H%x1f%s%x1f%b%x1e` (campos separados por 0x1f,
        registros por 0x1e: ningun mensaje de commit los contiene) y filtra en
        Python. Sigue pasando `--grep` como PRE-filtro barato: reduce el volumen
        pero ya no decide la membresia.
    After: `(shas, "")` en exito (lista posiblemente vacia). `(None, detail)` en
        cualquier fallo de git (OSError o rc != 0).
    """
    cmd = [
        "git",
        "log",
        # 0x1f separa campos y 0x1e registros: ningun mensaje de commit los
        # contiene, asi que el parseo no depende del contenido del cuerpo.
        "--format=%H%x1f%s%x1f%b%x1e",
        f"--grep={ticket_id}",
        "--fixed-strings",
        *since_args,
    ]
    try:
        result = subprocess.run(  # noqa: S603
            cmd,
            cwd=motor_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        return None, f"git log failed for {ticket_id}: {exc}"
    if result.returncode != 0:
        return None, (
            f"git log rc={result.returncode} for {ticket_id}: {result.stderr.strip()}"
        )
    shas = _shas_that_deliver(result.stdout, ticket_id)
    # WOT-2026-090w: excluir commits que tocan SOLO superficies de backlog
    shas = [s for s in shas if not _delivers_only_backlog_surfaces(motor_root, s)]
    return shas, ""


def _git_stdout(root: Path, args: list[str]) -> tuple[int, str]:
    """`git -C root <args>` -> (rc, stdout); rc=-1 si git no se pudo ejecutar."""
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return proc.returncode, proc.stdout


def _ticket_tip_sha(root: Path, shas: list[str]) -> tuple[str | None, str]:
    """El ULTIMO commit de un ticket: el unico objetivo del bucle (WOT-2026-143a).

    Opcion B del usuario (2026-10-30): el bucle de >=N lentes se exige por
    TICKET sobre su estado final, no por commit. B solo es cierta si el estado
    final del ticket es UN commit que contiene a los demas (H98), asi que el tip
    se elige por ANCESTRIA y no por el orden de `git log` (que no es topologico).

    Before: `shas` no vacio, los commits que ENTREGAN el ticket en `root`.
    During: descarta los merges (mas de un padre) salvo que TODOS lo sean (un
        ticket entregado solo por un merge conserva el merge, WOT-2026-090w); el
        tip es el candidato del que son ancestros TODOS los demas
        (`git merge-base --is-ancestor`, 1 llamada por par).
    After: `(sha, "")`; o `(None, FAIL_TARGETS_NOT_LINEAR ...)` si no hay un
        maximal unico (ramas divergentes) o git no pudo comprobarlo
        (fail-closed: nunca se elige un tip a ciegas).
    """
    rc, out = _git_stdout(root, ["rev-list", "--no-walk", "--parents", *shas])
    if rc != 0:
        return None, f"FAIL_TARGETS_NOT_LINEAR: git rev-list rc={rc} sobre {shas}"
    merges = {ln.split()[0] for ln in out.splitlines() if len(ln.split()) > 2}
    candidates = [s for s in shas if s not in merges] or list(shas)
    if len(candidates) == 1:
        return candidates[0], ""
    for cand in candidates:
        rcs = [
            _git_stdout(root, ["merge-base", "--is-ancestor", other, cand])[0]
            for other in candidates
            if other != cand
        ]
        if any(r not in (0, 1) for r in rcs):
            return None, f"FAIL_TARGETS_NOT_LINEAR: no se pudo comprobar {candidates}"
        if all(r == 0 for r in rcs):
            return cand, ""
    return None, (
        "FAIL_TARGETS_NOT_LINEAR: el estado final del ticket NO es un commit "
        f"unico (sin maximal entre {candidates}); squash antes del bucle (H98)"
    )


# WOT-2026-066i (D1): el `delivery_authority` DECLARADO se lee con la MISMA
# gramatica del parser existente `_read_delivery_authority`
# (.agent/agent_controller.py:1295), que acepta `delivery_authority: <valor>` y
# la forma castellana `Repo de autoridad: <valor>`. Se replica inline (regla de
# la casa: importar agent_controller desde scripts/ no es una superficie de
# import garantizada; precedentes replican el criterio con cita), MINUS su
# `default=`: D2 prohibe un default silencioso en un guard fail-closed, asi que
# la AUSENCIA debe seguir observable (None) y no colapsar a un valor.
# WOT-2026-066i: los dos unicos valores canonicos de `delivery_authority`.
# La regex de abajo ya solo captura estos dos, asi que hoy ningun valor ajeno
# llega desde el parser real; la constante existe para que la rama de topologia
# trivial no dependa de esa invariante REMOTA (leccion
# `guard-behind-a-guard-clause-never-runs`: una comprobacion cuya garantia vive
# en otra funcion deja de valer en cuanto alguien toca la otra funcion).
_VALID_DELIVERY_AUTHORITIES = frozenset({"repo_motor", "repo_destino"})

_DELIVERY_AUTHORITY_DECLARED_RE = re.compile(
    r"(?:delivery_authority|delivery\s+authority|repo\s+de\s+autoridad)\s*:?\**\s*"
    r"(`?)(repo_motor|repo_destino)\1",
    re.IGNORECASE,
)

# El work_plan vivo declara su ticket como `- **ID:** <TICKET-ID>`.
_WORK_PLAN_ID_RE = re.compile(r"\*\*ID:\*\*\s*([A-Z]{2,5}-\d{4}-\w+)", re.IGNORECASE)

# Los bloques de contrato frozen declaran `- **ticket_id:** <TICKET-ID>`.
_TICKET_ID_FIELD_RE = re.compile(
    r"ticket_id:\s*\**\s*([A-Z]{2,5}-\d{4}-\w+)", re.IGNORECASE
)


def _read_declared_authority_value(content: str) -> str | None:
    """Primer valor `delivery_authority` / `Repo de autoridad` del texto, o None.

    Sin default: la ausencia es None y el llamante debe fallar cerrado (D2).
    """
    m = _DELIVERY_AUTHORITY_DECLARED_RE.search(content or "")
    if m is None:
        return None
    return m.group(2).strip().lower()


def _split_contract_blocks(text: str) -> list[str]:
    """Divide ticket_contracts.md en bloques `## ` (precedente de la casa:
    check_contract_backlog_reconcile.find_frozen_ids)."""
    return [b for b in re.split(r"(?m)^## ", text or "") if b.strip()]


def _contract_block_for_ticket(text: str, ticket_id: str) -> str | None:
    """El bloque de contrato frozen que DECLARA `ticket_id`.

    Primario: el campo `ticket_id:` del bloque. Fallback: el id en la LINEA DE
    CABECERA del bloque, nunca el cuerpo (las dependencias y citas mencionan
    ids ajenos; precedente `_extract_ticket_id` de
    check_contract_backlog_reconcile). Gana el ultimo match: el fichero
    acumula por orden cronologico.
    """
    found: str | None = None
    for block in _split_contract_blocks(text):
        m = _TICKET_ID_FIELD_RE.search(block)
        if m is not None:
            if m.group(1) == ticket_id:
                found = block
            continue
        header = block.splitlines()[0] if block.splitlines() else ""
        if re.search(
            rf"(?<![0-9A-Za-z-]){re.escape(ticket_id)}(?![0-9A-Za-z_])", header
        ):
            found = block
    return found


def _backlog_ficha_block_for_ticket(text: str, ticket_id: str) -> str | None:
    """El bloque de la FICHA de `ticket_id` en backlog.md (WOT-2026-089m).

    Solo cuenta un encabezado `## `/`### ` que NOMBRA el ticket en su linea de
    cabecera; las filas de tabla y las menciones del cuerpo de otra ficha no son
    su ficha (mismo criterio que `_contract_block_for_ticket`). Gana el ultimo.
    """
    found: str | None = None
    for block in re.split(r"(?m)^#{2,3} ", text or ""):
        header = block.splitlines()[0] if block.splitlines() else ""
        if re.match(rf"\s*{re.escape(ticket_id)}(?![0-9A-Za-z_])", header):
            found = block
    return found


def _backlog_table_row_for_ticket(text: str, ticket_id: str) -> bool:
    """Fila de tabla de backlog cuyo ID es `ticket_id` (WOT-2026-073d).

    Before: `text` es el contenido crudo de una superficie de backlog.
    During: recorre las lineas que empiezan por `|` y compara el ID contra su
        CELDA exacta (segunda celda del formato `| <prioridad> | <ID> | ...`),
        nunca contra el texto libre de la linea: una mencion de pasada dentro
        de la fila de OTRO ticket no es fila propia (leccion
        `spurious-hit-needs-negative-control`).
    After: True si existe una fila de tabla del ticket; False en cualquier otro
        caso. No lanza (entrada None o vacia -> False).
    """
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.split("|")]
        if len(cells) > 2 and cells[2] == ticket_id:
            return True
    return False


def _ticket_has_backlog_row(project_root: Path, ticket_id: str) -> bool:
    """True si `ticket_id` tiene fila/ficha propia en alguna superficie de backlog.

    Before: `project_root` es la raiz del repo_destino; las DOS superficies de
        backlog son `backlog.md` (cola viva, `BACKLOG_REL`) y
        `_archive/backlog_done.md` (archive, `BACKLOG_ARCHIVE_REL`).
    During: en cada superficie legible busca las DOS formas reales de fila
        propia: el bloque de ficha `## `/`### <ID>` (reusa
        `_backlog_ficha_block_for_ticket`, WOT-2026-089m) y la fila de tabla
        `| <prioridad> | <ID> | ...` (`_backlog_table_row_for_ticket`). Una
        mencion en prosa o en la fila de OTRO ticket no cuenta; este criterio
        es de EXISTENCIA, no de valor declarado.
    After: True si cualquiera de las dos superficies registra una fila/ficha
        propia; False si ninguna la tiene (incluye "ninguna superficie
        existe"). `OSError`/`UnicodeDecodeError` degradan a superficie ausente:
        nunca lanza.
    """
    for rel in (BACKLOG_REL, BACKLOG_ARCHIVE_REL):
        try:
            content = (project_root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _backlog_ficha_block_for_ticket(content, ticket_id) is not None:
            return True
        if _backlog_table_row_for_ticket(content, ticket_id):
            return True
    return False


def _surface_text_for_ticket(path: Path, ticket_id: str) -> str | None:
    """Texto de `path` que cuenta como contrato de `ticket_id`, o None.

    Un work_plan solo cuenta si declara `ticket_id` como su `**ID:**`; de
    `ticket_contracts.md` cuenta solo el bloque del ticket (nunca el fichero
    entero). Cualquier otra superficie se lee entera. Nunca lanza.
    """
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if path.name.startswith("work_plan"):
        m = _WORK_PLAN_ID_RE.search(content)
        return content if m is not None and m.group(1) == ticket_id else None
    if path.name == "ticket_contracts.md":
        return _contract_block_for_ticket(content, ticket_id)
    return content


def _authority_from_backlog_ficha(path: Path, ticket_id: str) -> str | None:
    """`delivery_authority` de la ficha de `ticket_id` en `path`; None si no
    se puede leer, no hay ficha o la ficha no lo declara (nunca lanza)."""
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    ficha = _backlog_ficha_block_for_ticket(content, ticket_id)
    return _read_declared_authority_value(ficha) if ficha is not None else None


def _declared_authority_from_surfaces(
    ticket_id: str, surfaces: list[Path]
) -> str | None:
    """Valor declarado entre superficies, con precedencia y deteccion de
    conflicto; nunca lanza; read-only.

    Un work_plan solo cuenta si declara `ticket_id` como su `**ID:**` (el plan
    de OTRO ticket no es contrato de este; ese guard tambien neutraliza una
    colision de nombre del glob `work_plan_<ID>*.md` con un vecino). Si DOS
    superficies declaran valores DISTINTOS no hay veredicto: None ->
    fail-closed (D2). Nunca first-wins silencioso sobre una discordancia
    (review del Manager, B2 de WOT-2026-066i): un work_plan archivado no puede
    pisar al contrato frozen vigente, y dos valores en pugna no se resuelven
    por orden de lectura.
    """
    first: str | None = None
    fallback: str | None = None
    for path in surfaces:
        if path.name == "backlog.md":
            fallback = _authority_from_backlog_ficha(path, ticket_id)
            continue
        content = _surface_text_for_ticket(path, ticket_id)
        value = _read_declared_authority_value(content) if content else None
        if value is None:
            continue
        if first is None:
            first = value
        elif value != first:
            return None
    return first or fallback


def _glob_work_plans(base: Path, ticket_id: str) -> list[Path]:
    """`work_plan_<ID>*.md` bajo `base`; [] si la superficie no existe o no es
    legible (nunca lanza). Los hits pasan ademas el guard del `**ID:**` dentro
    del fichero, asi que un vecino cuyo nombre colisione no declara autoridad."""
    try:
        return sorted(base.glob(f"work_plan_{ticket_id}*.md"))
    except OSError:
        return []


def _root_authority_surfaces(root: Path, ticket_id: str) -> list[Path]:
    """Superficies de `root` para `ticket_id`, en orden de precedencia.

    Before: `root` es la raiz del repositorio y `ticket_id` el identificador
        completo. El plan vivo activo es el contrato en fuerza; los ficheros
        per-ticket vivos le siguen; el contrato FROZEN es la fuente canonica
        cuando no hay nada vivo; el work_plan ARCHIVADO es el ultimo recurso
        historico y NUNCA pisa al frozen.
    During: busca los work_plan per-ticket vivos en `collaboration/` y
        `planning/` (WOT-2026-067k), despues los contratos frozen y archivados,
        y anade `FICHA_<ID>.md` como superficie normal inmediatamente despues
        de los work_plan archivados y antes de `backlog.md`. Una discordancia
        entre superficies no se resuelve por orden, sino que es indecidible
        (D2).
    After: devuelve la lista ordenada de superficies, con `backlog.md` como
        ultimo recurso; no lee ni modifica el contenido y nunca lanza.
    """
    surfaces = [root / ".agent" / "collaboration" / "work_plan.md"]
    surfaces.extend(_glob_work_plans(root / ".agent" / "collaboration", ticket_id))
    surfaces.extend(_glob_work_plans(root / ".agent" / "planning", ticket_id))
    surfaces.append(root / ".agent" / "planning" / "ticket_contracts.md")
    surfaces.extend(
        _glob_work_plans(root / ".agent" / "collaboration" / "_archive", ticket_id)
    )
    surfaces.append(root / ".agent" / "collaboration" / f"FICHA_{ticket_id}.md")
    # Ultimo recurso (WOT-2026-089m): la ficha del backlog. Solo la consulta
    # `_declared_authority_from_surfaces` cuando NINGUNA superficie anterior
    # declara, asi que no puede cambiar el veredicto de un ticket con contrato.
    surfaces.append(root / BACKLOG_REL)
    return surfaces


def _ticket_has_contract_surface(project_root: Path, ticket_id: str) -> bool:
    """True si el ticket tiene contrato propio fuera del backlog (WOT-2026-073d).

    Before: `project_root` es la raiz del repo_destino.
    During: consulta las MISMAS superficies que `_root_authority_surfaces` (plan
        vivo, work_plan per-ticket vivos en `collaboration/` y `planning/`,
        contrato frozen y work_plan archivados) reusando
        `_surface_text_for_ticket` (guard del `**ID:**`/bloque) y
        `_glob_work_plans`. NO toca la resolucion de autoridad: solo responde a
        la pregunta de EXISTENCIA de contrato.
    After: True si alguna superficie declara el ticket como contrato propio
        (aunque omita `delivery_authority`); False si ninguna. Cada lectura
        fallida degrada a superficie ausente: nunca lanza.
    """
    candidates = [
        project_root / ".agent" / "collaboration" / "work_plan.md",
        *_glob_work_plans(project_root / ".agent" / "collaboration", ticket_id),
        *_glob_work_plans(project_root / ".agent" / "planning", ticket_id),
        project_root / ".agent" / "planning" / "ticket_contracts.md",
        *_glob_work_plans(
            project_root / ".agent" / "collaboration" / "_archive", ticket_id
        ),
    ]
    return any(
        _surface_text_for_ticket(path, ticket_id) is not None for path in candidates
    )


def _read_declared_delivery_authority(
    ticket_id: str,
    project_root: Path,
    motor_root: Path,
    extract_prefix_fn,
    resolve_prefix_fn,
) -> str | None:
    """Lee el `delivery_authority` DECLARADO para `ticket_id` (WOT-2026-066i D1).

    Before: `ticket_id` es el identificador completo; `project_root` es la raiz
        del proyecto que se consulta primero y `motor_root` la raiz del motor.
    During: recorre, por raiz, el plan vivo activo, los ficheros per-ticket
        vivos, el contrato frozen (`ticket_contracts.md`), los work_plan
        archivados, la superficie normal exacta `FICHA_<ID>.md` inmediatamente
        despues de los archivados y antes de `backlog.md`, y finalmente
        `backlog.md` como ultimo recurso (B2 del review). Si dos superficies
        declaran valores distintos, devuelve None (fail-closed, D2).

    Raices consultadas, en orden; la primera que declara un valor univoco gana:

      1. ``project_root`` -- plan vivo SOLO si el plan declara `ticket_id`
         como su `**ID:**` (el plan activo de la sesion).
      2. Los work_plan de ese ticket junto al vivo y en `_archive/`
         (`work_plan_<ID>*.md`): la superficie real de los tickets historicos
         (medido 2026-09-06: el contrato de un ticket de prefijo ajeno
         entregado al motor vive en el work_plan archivado del propio destino,
         con el campo declarado).
      3. La FICHA exacta `FICHA_<ID>.md` del destino, antes del `backlog.md`
         ultimo recurso y sin glob ni fallback por prefijo.
      4. El DESTINO propio del ticket (`resolve_prefix`), mismas superficies --
         leer contratos alojados en un destino es explicitamente legitimo
         (contrato WOT-2026-066i). Se omite cuando resuelve a project_root
         (ya cubierto por 1-2).

    After: devuelve `repo_motor` / `repo_destino`, o None cuando NINGUNA
    superficie lo declara (o dos discrepan): el llamante debe fallar cerrado
    (D2), nunca aplicar un default. Nunca lanza; cada fallo de lectura degrada
    a "superficie ausente". Read-only.
    """
    declared = _declared_authority_from_surfaces(
        ticket_id, _root_authority_surfaces(project_root, ticket_id)
    )
    if declared is not None:
        return declared

    if extract_prefix_fn is None or resolve_prefix_fn is None:
        return None
    try:
        prefix = extract_prefix_fn(ticket_id)
    except Exception:
        return None
    if prefix is None:
        return None
    try:
        dest = resolve_prefix_fn(prefix, motor_root)
    except Exception:
        dest = None
    if dest is None or dest == project_root:
        return None
    return _declared_authority_from_surfaces(
        ticket_id, _root_authority_surfaces(dest, ticket_id)
    )


def _absence_fail_detail(ticket_id: str) -> str:
    """Detail fail-closed de D2: ticket sin `delivery_authority` declarado.

    Unico texto para las DOS ramas de ausencia (topologia trivial y two-repo):
    la ausencia nunca se resuelve con un default, ni siquiera cuando hay una
    sola raiz candidata (review del Manager, B1 de WOT-2026-066i).
    """
    return (
        f"FAIL_TARGETS_MISSING: {ticket_id} no declara delivery_authority "
        "en ninguna superficie de contrato legible; se rechaza adivinar la "
        "raiz autoritativa desde el prefijo del id (WOT-2026-066i D2; "
        "un default silencioso esta prohibido en un guard fail-closed)"
    )


def _resolve_trivial_topology(
    ticket_id: str,
    motor_root: Path,
    declared_authority: str | None,
) -> tuple[Path, Path | None, bool, str, str]:
    """Rama de topologia trivial (``project_root == motor_root``), separada
    por reparto de ciclomatica (precedente `prepush_check._loop_accreditation_
    failures`). Un despliegue de repo unico concentra todas las superficies de
    entrega; repo_motor y repo_destino denotan el MISMO repo fisico. Valor
    declarado -> la unica raiz candidata. Ausencia -> fail-closed (D2): aqui
    es donde el default silencioso estaria escondido, y ahi es donde se
    prohibe (B1 del review del Manager).
    """
    if not (declared_authority or "").strip():
        return motor_root, None, False, "", _absence_fail_detail(ticket_id)
    if declared_authority not in _VALID_DELIVERY_AUTHORITIES:
        return (
            motor_root,
            None,
            False,
            "",
            (
                f"FAIL_TARGETS_MISSING: {ticket_id} declara un "
                f"delivery_authority no reconocido ({declared_authority!r}); "
                "los valores canonicos son repo_motor y repo_destino. No se "
                "adivina la raiz autoritativa (WOT-2026-066i D2)"
            ),
        )
    return motor_root, None, False, "", ""


def _resolution_cause(resolve_prefix_fn, prefix) -> str:
    """Suffix naming WHY the prefix did not resolve (WOT-2026-126b, DoD 4).

    Before: ``resolve_prefix_fn`` is the callback that just failed for ``prefix``.
        If it is the ``_known_prefix_adapter`` it carries ``last_resolution`` and
        ``last_prefix``; any other callable (a test fake, the plain resolver) does
        not.
    During: reads those two attributes with ``getattr`` (no signature change) and
        only trusts ``last_resolution`` when ``last_prefix == prefix``, so a stale
        result from an earlier ticket is never attributed to this one.
        ``prefix_resolver.describe_reason`` words it (it also names the local
        override when that is the legitimate way out).
    After: ``" [causa de la resolucion: <reason>]"`` or ``""`` when the callback
        offers no cause. Never raises.
    """
    resolution = getattr(resolve_prefix_fn, "last_resolution", None)
    if resolution is None or getattr(resolve_prefix_fn, "last_prefix", None) != prefix:
        return ""
    try:
        from scripts.prefix_resolver import describe_reason

        cause = describe_reason(resolution, prefix)
    except Exception:
        cause = str(getattr(resolution, "reason", ""))
    return f" [causa de la resolucion: {cause}]" if cause else ""


def _resolve_authoritative_repo(
    ticket_id: str,
    motor_root: Path,
    extract_prefix_fn,
    resolve_prefix_fn,
    declared_authority: str | None = None,
    project_root: Path | None = None,
) -> tuple[Path, Path | None, bool, str, str]:
    """Resolve the authoritative repo for a ticket by its DECLARED
    ``delivery_authority`` (WOT-2026-066i), not by its id prefix.

    WOT-2026-048b resolvia por prefijo con un caso especial hardcodeado para
    ``WOT-``. Eso ignoraba el campo que el propio contrato del ticket declara y
    des-raizaba todo ticket cuyo repo de ENTREGA difiere de su prefijo de
    ORIGEN (medido 2026-09-06: tickets de prefijo ajeno que declaran
    ``repo_motor`` resolvian al destino y bloqueaban el cierre con
    FAIL_TARGETS_MISSING). El prefijo DEJA de ser fuente de resolucion (D1):
    solo LOCALIZA la raiz destino, que es un hecho de topologia
    (prefix_resolver), no una decision de politica.

    Before: ``motor_root`` es una raiz resoluble; ``declared_authority`` es el
        valor leido de las superficies de contrato del ticket
        (``_read_declared_delivery_authority``): ``repo_motor``,
        ``repo_destino``, o None cuando ninguna superficie lo declara.
    During: Topologia trivial (``project_root == motor_root``): un despliegue
        de repo unico concentra todas las superficies de entrega, y
        ``repo_motor`` y ``repo_destino`` denotan el MISMO repo fisico, asi
        que cualquier valor DECLARADO se satisface con la unica raiz
        candidata. La AUSENCIA, en cambio, sigue siendo fail-closed (D2) con
        el detail de ``_absence_fail_detail``: la topologia trivial NO
        convierte la ausencia en default -- es la rama donde nadie mira, y el
        CG prohibe el default silencioso justo ahi (review del Manager, B1).
        ``repo_motor`` (two-repo) -> motor_root, con el destino resuelto por
        prefijo como raiz de control (best-effort: un destino no resoluble
        solo desactiva el control). ``repo_destino`` (two-repo) -> la raiz
        destino resuelta por prefijo, con motor_root de control; si el destino
        no puede localizarse, el gate falla cerrado. ``None`` (ausencia,
        two-repo) es fail-closed (D2): el quinto elemento lleva un detail
        ``FAIL_TARGETS_MISSING`` que NOMBRA el ticket -- nunca un default,
        nunca "vuelvo al prefijo".
    After: ``(authoritative_root, other_root_for_control, skip, warn_detail,
        fail_detail)``. ``fail_detail`` no vacio obliga al llamante a
        convertirlo en FAIL bloqueante. ``skip``/``warn_detail`` se conservan
        por compatibilidad de forma y quedan inactivos: D2 retiro la rama
        WARN-skip de prefijo no resoluble.
    """
    if project_root is not None and project_root == motor_root:
        return _resolve_trivial_topology(ticket_id, motor_root, declared_authority)
    if declared_authority == "repo_motor":
        other: Path | None = None
        if extract_prefix_fn is not None and resolve_prefix_fn is not None:
            try:
                dest = resolve_prefix_fn(extract_prefix_fn(ticket_id), motor_root)
            except Exception:
                dest = None
            if dest is not None and dest != motor_root:
                other = dest
        return motor_root, other, False, "", ""
    if declared_authority == "repo_destino":
        dest = None
        prefix = None
        if extract_prefix_fn is not None and resolve_prefix_fn is not None:
            try:
                prefix = extract_prefix_fn(ticket_id)
                dest = resolve_prefix_fn(prefix, motor_root)
            except Exception:
                dest = None
        if dest is None:
            return (
                motor_root,
                None,
                False,
                "",
                (
                    f"FAIL_TARGETS_MISSING: {ticket_id} declara "
                    "delivery_authority repo_destino pero su prefijo no "
                    "resuelve a ninguna raiz destino; no se adivina la raiz "
                    "(WOT-2026-066i D2)" + _resolution_cause(resolve_prefix_fn, prefix)
                ),
            )
        return dest, (motor_root if dest != motor_root else None), False, "", ""
    return (
        motor_root,
        None,
        False,
        "",
        _absence_fail_detail(ticket_id),
    )


@dataclass
class _TicketTargetResult:
    lines: list[str]
    status: str  # "PASS", "WARN", "FAIL"
    detail: str = ""
    blocking: bool = False


def _no_own_surface_warn_detail(ticket_id: str) -> str:
    """Detail WARN de exclusion por ausencia total de superficie (WOT-2026-073d).

    Un ticket sin fila/ficha en ninguna superficie de backlog y sin contrato
    propio no puede declarar `delivery_authority` por ninguna via: se EXCLUYE
    de la certificacion con un WARN que lo nombra, sin fabricar el campo y sin
    relajar el FAIL de un ticket que SI tiene donde declararlo.
    """
    return (
        f"{ticket_id}: sin fila/ficha propia en ninguna superficie de backlog "
        "(backlog.md, _archive/backlog_done.md) ni contrato propio "
        "(work_plan/ticket_contracts); excluido de la certificacion de gobierno, "
        "no se fabrica delivery_authority (WOT-2026-073d)"
    )


def _excluded_no_own_surface(
    declared: str | None, project_root: Path, ticket_id: str
) -> bool:
    """True si procede la EXCLUSION WARN por ausencia total de superficie.

    Before: `declared` es el valor leido de las superficies (o None);
        `project_root` la raiz del destino; `ticket_id` el ticket.
    During: exige las TRES condiciones: nadie declaro el campo Y no hay
        fila/ficha en ninguna superficie de backlog Y no hay contrato propio
        (work_plan/ticket_contracts). Es la comprobacion compartida por el
        cierre real y por su dry-run (WOT-2026-073d).
    After: True solo cuando el campo no puede existir estructuralmente; False
        en cuanto una superficie propia existe (el FAIL D2 sigue su curso).
    """
    return (
        declared is None
        and not _ticket_has_backlog_row(project_root, ticket_id)
        and not _ticket_has_contract_surface(project_root, ticket_id)
    )


def _process_ticket_targets(
    ticket_id: str,
    project_root: Path,
    motor_root: Path,
    extract_prefix_fn,
    resolve_prefix_fn,
    since_args: list[str],
    read_authority_fn=None,
) -> _TicketTargetResult:
    """Process a single ticket for loop execution targets.

    WOT-2026-048b. WOT-2026-066i: resuelve la raiz autoritativa por el
    `delivery_authority` DECLARADO del ticket (la ausencia es FAIL bloqueante,
    D2), busca ahi los commits y corre una consulta de control cuando la raiz
    autoritativa esta vacia. WOT-2026-073d: un ticket SIN fila/ficha propia en
    ninguna superficie de backlog y SIN contrato propio se EXCLUYE con WARN
    antes de resolver; el ticket CON superficie que omite el campo sigue
    fail-closed (D2). WOT-2026-058o: cada linea producida porta el token de
    procedencia `LOOP_TARGETS_SOURCE_TOKEN` (`source=session-close`) -- el
    escritor legitimo se declara EN la linea para que el auditor distinga un
    target del cierre de uno editado a mano.
    """

    def _default_read_authority(tid: str) -> str | None:
        return _read_declared_delivery_authority(
            tid, project_root, motor_root, extract_prefix_fn, resolve_prefix_fn
        )

    # Reparto de ciclomatica: el `or` sustituye al `if is None` (equivalente en
    # la practica: un callable inyectado siempre es truthy) y deja sitio a la
    # rama nueva de WOT-2026-073d sin rebasar el umbral C901 de la funcion.
    read_authority_fn = read_authority_fn or _default_read_authority
    declared_authority = read_authority_fn(ticket_id)
    if _excluded_no_own_surface(declared_authority, project_root, ticket_id):
        # WOT-2026-073d: sin fila ni contrato propio el campo no puede existir
        # estructuralmente -> exclusion WARN. Un ticket CON superficie que omite
        # el campo sigue por `_resolve_authoritative_repo` (FAIL D2 intacto).
        return _TicketTargetResult([], "WARN", _no_own_surface_warn_detail(ticket_id))
    authoritative_root, other_root, skip, warn, fail_detail = (
        _resolve_authoritative_repo(
            ticket_id,
            motor_root,
            extract_prefix_fn,
            resolve_prefix_fn,
            declared_authority=declared_authority,
            project_root=project_root,
        )
    )
    if fail_detail:
        return _TicketTargetResult([], "FAIL", fail_detail, blocking=True)
    if skip:
        return _TicketTargetResult([], "WARN", warn)

    shas, error_detail = _git_log_shas_for_ticket(
        authoritative_root, ticket_id, since_args
    )
    if shas is None:
        return _TicketTargetResult([], "SKIP", error_detail)

    if not shas and other_root is not None:
        # WOT-2026-070g: antes de acusar de AUSENCIA, comprueba el autoritativo
        # SIN ventana. Medido en produccion 2026-09-19: un ticket con 3 commits
        # REALES en el motor -- uno de ellos el HEAD sellado por la suite -- se
        # declaraba "not in authoritative repo" porque caian FUERA de la ventana
        # de sesion (motor commiteado de madrugada, destino por la manana, con
        # la ventana arrancando entre medias). Probe: misma consulta y mismo
        # repo, `--since=<dia-anterior>` -> 3 commits, `--since=<hoy-01:00>` -> 0.
        # En la topologia motor+destino, commitear en los dos repos con horas de
        # diferencia es el flujo NORMAL: el falso FAIL bloqueaba el cierre de un
        # ticket correctamente entregado y ademas mandaba el diagnostico al
        # sitio equivocado (parecia `delivery_authority`, era la ventana).
        outside_window, _ = _git_log_shas_for_ticket(authoritative_root, ticket_id, [])
        if outside_window:
            return _TicketTargetResult(
                [],
                "WARN",
                f"{ticket_id}: sin commits en la ventana de sesion, pero el "
                f"repo autoritativo ({authoritative_root}) SI los tiene "
                f"({len(outside_window)} fuera de la ventana). No es ausencia "
                f"del repo: es ausencia de la ventana.",
            )
        ctrl_shas, _ = _git_log_shas_for_ticket(other_root, ticket_id, since_args)
        if ctrl_shas:
            return _TicketTargetResult(
                [],
                "FAIL",
                f"FAIL_TARGETS_MISSING: {ticket_id} sin commits en el repo "
                f"autoritativo ({authoritative_root}) -- ni en la ventana ni "
                f"fuera de ella -- pero SI en {other_root}",
                blocking=True,
            )

    if not shas:
        return _TicketTargetResult([], "PASS")

    return _ticket_tip_target(
        ticket_id, project_root, authoritative_root, declared_authority, shas
    )


def _ticket_tip_target(
    ticket_id: str,
    project_root: Path,
    authoritative_root: Path,
    declared_authority: str | None,
    shas: list[str],
) -> _TicketTargetResult:
    """UN objetivo por TICKET, el de su ultimo commit (WOT-2026-143a).

    El bucle se exige sobre el estado final del ticket, no por commit. Sin
    maximal unico el escritor FALLA bloqueante: B solo funciona si el estado
    final es un commit (`_ticket_tip_sha`).
    """
    tip, tip_error = _ticket_tip_sha(authoritative_root, shas)
    if tip is None:
        return _TicketTargetResult(
            [], "FAIL", f"{ticket_id}: {tip_error}", blocking=True
        )
    dtype, declared = _resolve_deliverable_type_for_ticket_detailed(
        project_root, ticket_id
    )
    # WOT-2026-048w: an undeclared (guessed) deliverable_type gets its own
    # token so a consumer that reads it can tell a fact from a fallback;
    # the declared (common) case keeps the line byte-identical to before.
    undeclared_token = "" if declared else " declared=false"
    return _TicketTargetResult(
        [
            f"{tip} {dtype}{undeclared_token} phase={LOOP_EXECUTION_PHASE} "
            f"delivery_authority={declared_authority} {LOOP_TARGETS_SOURCE_TOKEN}"
        ],
        "PASS",
        f"{ticket_id}: tip {tip[:12]} de {len(shas)} commit(s) que lo entregan",
    )


def _known_prefix_adapter(
    resolve_prefix_known, resolve_prefix, known_destination: Path
):
    """`resolve_prefix_fn` adapter that resolves the KNOWN destination first.

    WOT-2026-126b. Before: ``resolve_prefix_known`` / ``resolve_prefix`` are
        ``prefix_resolver``'s functions (None when the import failed);
        ``known_destination`` is the session ``project_root``.
    During: wraps them as ``(prefix, motor_root) -> Optional[Path]``, so the
        three call sites (`_read_declared_delivery_authority`,
        `_resolve_authoritative_repo` x2) keep their signature and the test
        callbacks (which patch ``prefix_resolver.resolve_prefix``) stay valid.
        The known destination is tried first; if it does not match, the plain
        ``resolve_prefix`` answers (it is itself fail-closed in a T3 layout, so
        a failed known step never turns into a sibling scan there).
    The callback signature stays ``Optional[Path]`` (DoD 3), so the CAUSE of a
        failed resolution travels beside the return value, on the adapter:
        ``last_resolution`` (final ``Resolution``), ``last_known_resolution`` (the
        full answer of ``resolve_prefix_known`` with the known destination --
        override, known match and, where meaningful, scan -- not just the known
        step) and ``last_prefix`` (the prefix they
        belong to). ``_resolution_cause`` reads them to put the cause in the
        FAIL detail of ``_resolve_authoritative_repo`` (DoD 4). PROVENANCE
        (WOT-2026-126b M3): when the known step fails and the plain
        ``resolve_prefix`` fallback ANSWERS, ``last_resolution`` is
        ``Resolution(found, "map")`` -- the plain resolver reports no reason, so
        the exact provenance of that answer (scan of a scannable layout, a
        patched seam) is not recoverable -- while ``last_known_resolution`` keeps
        why the known-destination resolver did not match. When the fallback also fails,
        ``last_resolution`` is the known step's Resolution. The three attributes
        are cleared BEFORE each call, so a call that raises leaves no cause behind
        (a stale one of an earlier call for the same prefix would be misattributed).
    After: the adapter, or None when either function is None.
    """
    if resolve_prefix_known is None or resolve_prefix is None:
        return None

    def _resolve(prefix, motor_root):
        _resolve.last_resolution = None
        _resolve.last_known_resolution = None
        _resolve.last_prefix = None
        resolution = resolve_prefix_known(prefix, motor_root, known_destination)
        known_step = resolution
        found = resolution.path
        if found is None:
            found = resolve_prefix(prefix, motor_root)
            if found is not None:
                resolution = type(resolution)(found, "map")
        _resolve.last_known_resolution = known_step
        _resolve.last_resolution = resolution
        _resolve.last_prefix = prefix
        return found

    _resolve.last_resolution = None
    _resolve.last_known_resolution = None
    _resolve.last_prefix = None
    return _resolve


@dataclass
class _WriterSetup:
    motor_root: Path
    extract_prefix_fn: Any
    resolve_prefix_fn: Any
    since_args: list[str]
    window_detail: str


def _resolve_writer_setup(
    project_root: Path, window_start: datetime | None
) -> _WriterSetup | StepResult:
    """Resolve motor_root, prefix resolvers, and window args for the writer.

    Returns _WriterSetup on success, or a SKIP StepResult on failure.
    """
    try:
        from runtime.motor_link import resolve_motor_root
    except ImportError:
        return StepResult(
            name="write_loop_execution_targets",
            status="SKIP",
            detail="runtime.motor_link not available; writer skipped",
        )

    motor_root = resolve_motor_root(project_root)
    if motor_root is None:
        return StepResult(
            name="write_loop_execution_targets",
            status="SKIP",
            detail="motor_root not resolvable; writer skipped",
        )

    try:
        from scripts.prefix_resolver import (
            extract_prefix,
            resolve_prefix,
            resolve_prefix_known,
        )
    except ImportError:
        extract_prefix = None  # type: ignore[assignment]
        resolve_prefix = resolve_prefix_known = None  # type: ignore[assignment]
    resolve_prefix = _known_prefix_adapter(
        resolve_prefix_known, resolve_prefix, project_root
    )

    since_args: list[str] = []
    window_detail = "no window filter (None: this flight's window is open)"
    if window_start is not None:
        since_iso = window_start.strftime("%Y-%m-%dT%H:%M:%S")
        since_args = [f"--since={since_iso}"]
        window_detail = f"--since={since_iso}"

    return _WriterSetup(
        motor_root, extract_prefix, resolve_prefix, since_args, window_detail
    )


_GIT_NOOP_MARKERS = ("nothing to commit", "nothing added")
_GIT_ADD_NOOP_MARKERS = ("ignored by one of your", "nothing to add")


def _run_git_step(
    argv: list[str], project_root: Path, noop_markers: tuple[str, ...]
) -> str | None:
    """Run one git subprocess step. Returns None on success or tolerated
    no-op, or an error string (first 200 chars of stderr) otherwise.
    """
    result = subprocess.run(  # noqa: S603
        argv,
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 0:
        return None
    combined = (result.stdout + result.stderr).lower()
    if any(marker in combined for marker in noop_markers):
        return None
    return result.stderr[:200]


def _commit_targets_file(
    project_root: Path, targets_path: Path, lines: list[str]
) -> str:
    """Commit ``targets_path`` (create or delete) so that ``git status``
    stays clean for the next ``prepush_check`` step.

    WOT-2026-060k.  When ``lines`` is non-empty the file was just created or
    updated -- ``git add`` it and commit.  When ``lines`` is empty the file was
    deleted -- ``git add`` it (to stage the deletion) and commit.

    Returns an error string on failure, empty string on success.  Git failures
    (no repo, no identity, ...) degrade silently: the caller will return SKIP.

    Special cases that are treated as SUCCESS:
      - ``git add`` fails because the file is ignored by ``.gitignore``:
        the file does not appear in ``git status`` anyway.
      - ``git add`` fails because the file is already committed (no changes):
        nothing more to commit.
      - ``git commit`` fails with "nothing to commit": nothing more to commit.
    """
    deleting = not targets_path.exists()
    message = (
        "WOT-2026-060k: remove loop_execution_targets.txt"
        if deleting
        else "WOT-2026-060k: write loop_execution_targets.txt"
    )
    add_markers = () if deleting else _GIT_ADD_NOOP_MARKERS
    try:
        add_err = _run_git_step(
            ["git", "add", "--", str(targets_path)], project_root, add_markers
        )
        if add_err is not None:
            # Deleting: an `add` failure means the file was already
            # untracked -- nothing to stage, and git status won't list it.
            return "" if deleting else f"git add: {add_err}"
        commit_err = _run_git_step(
            ["git", "commit", "--message", message],
            project_root,
            _GIT_NOOP_MARKERS,
        )
        if commit_err is not None:
            label = "git commit (delete)" if deleting else "git commit"
            return f"{label}: {commit_err}"
        return ""
    except subprocess.TimeoutExpired:
        return "git operation timed out"
    except OSError as exc:
        return f"git OSError: {exc}"


def _finalize_targets_result(
    name: str,
    lines: list[str],
    ticket_ids: list[str],
    worst_status: str,
    detail_parts: list[str],
    targets_path: Path,
    window_detail: str,
) -> StepResult:
    """Build the final StepResult for the writer step."""
    if worst_status == "FAIL":
        return StepResult(
            name=name,
            status="FAIL",
            detail="; ".join(detail_parts) if detail_parts else "targets missing",
            blocking=True,
        )

    if not lines:
        # WOT-2026-066a (F1b): el ambito no puede VACIARSE en silencio.
        #
        # Sin fichero, `check_loop_execution` hace SKIP NO bloqueante, asi que
        # un ambito vaciado seria indistinguible de uno correcto: el falso verde
        # exacto que la barrera existe para impedir. Medido 2026-09-04: una
        # propuesta de excluir tickets archivados sacaba 6 de 9 --incluido el de
        # la propia sesion-- y habria borrado el fichero sin dejar rastro.
        #
        # ALCANCE DELIBERADO, y por que no es mas amplio: solo dispara cuando
        # HABIA targets declarados y ahora no quedaria ninguno. "Ticket resuelto
        # sin commits" es un caso LEGITIMO por diseno --lo pinea
        # `test_control_negative_ticket_with_no_commits_no_file`, y un ticket
        # documental no tiene por que producir commits--, asi que exigir
        # "tickets => ambito no vacio" convertiria en error el caso normal.
        # Se probo: rompia 7 tests que describen comportamiento correcto.
        # La regresion que este guard caza es la PERDIDA de un ambito que
        # existia, no la ausencia de uno que nunca hubo.
        if ticket_ids and targets_path.exists():
            # Fail-CLOSED al leer: un fichero existente pero ilegible (sharing
            # violation, AV, encoding roto) no puede asimilarse a "no habia
            # nada". `UnicodeDecodeError` NO es `OSError`: se atrapa aparte.
            try:
                previo = [
                    ln
                    for ln in targets_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
            except (OSError, UnicodeDecodeError) as exc:
                return StepResult(
                    name=name,
                    status="FAIL",
                    detail=(
                        f"FAIL_TARGETS_UNREADABLE: {targets_path} existe pero no "
                        f"se pudo leer ({exc}); con tickets resueltos "
                        f"({', '.join(ticket_ids)}) no se asume ambito vacio."
                    ),
                )
            if previo:
                return StepResult(
                    name=name,
                    status="FAIL",
                    detail=(
                        "FAIL_TARGETS_EMPTIED: el ambito quedaria VACIO partiendo "
                        f"de {len(previo)} target(s), con tickets resueltos "
                        f"({', '.join(ticket_ids)}). No se borra el fichero: sin "
                        "el, el guard hace SKIP no bloqueante."
                    ),
                )
        if targets_path.exists():
            targets_path.unlink()
        detail = (
            f"nothing to declare (tickets={ticket_ids or 'none'}, "
            f"window={window_detail}); file removed if present"
        )
        if detail_parts:
            detail += "; " + "; ".join(detail_parts)
        return StepResult(name=name, status=worst_status, detail=detail)

    targets_path.parent.mkdir(parents=True, exist_ok=True)
    targets_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    detail = (
        f"wrote {len(lines)} commit line(s) for {len(ticket_ids)} "
        f"ticket(s); window={window_detail}"
    )
    if detail_parts:
        detail += "; " + "; ".join(detail_parts)
    return StepResult(name=name, status=worst_status, detail=detail)


def _dry_run_targets_prediction(
    project_root: Path, ticket_ids: list[str]
) -> StepResult:
    """Dry-run del writer: SKIP, salvo que el cierre real fallaria (WOT-2026-089m).

    Antes devolvia SKIP incondicional y el cierre real fallaba despues en
    FAIL_TARGETS_MISSING (medido 2026-10-02): un dry-run que oculta un FAIL
    bloqueante no previsualiza nada. La resolucion de autoridad es de SOLO
    LECTURA (no corre git log ni toca el fichero de targets), asi que se puede
    adelantar; el resultado es WARN (no bloqueante: es una prediccion).
    """
    skip = StepResult(
        name="write_loop_execution_targets",
        status="SKIP",
        detail="Skipped in dry-run mode",
    )
    setup = _resolve_writer_setup(project_root, None)
    if isinstance(setup, StepResult):
        return skip
    predicted: list[str] = []
    excluded: list[str] = []
    for ticket_id in ticket_ids:
        declared = _read_declared_delivery_authority(
            ticket_id,
            project_root,
            setup.motor_root,
            setup.extract_prefix_fn,
            setup.resolve_prefix_fn,
        )
        if _excluded_no_own_surface(declared, project_root, ticket_id):
            # WOT-2026-073d: replica la comprobacion del cierre real para que el
            # dry-run prediga la EXCLUSION (WARN), no un FAIL que ya no ocurre.
            excluded.append(_no_own_surface_warn_detail(ticket_id))
            continue
        *_, fail_detail = _resolve_authoritative_repo(
            ticket_id,
            setup.motor_root,
            setup.extract_prefix_fn,
            setup.resolve_prefix_fn,
            declared_authority=declared,
            project_root=project_root,
        )
        if fail_detail:
            predicted.append(fail_detail)
    if not predicted and not excluded:
        return skip
    parts: list[str] = []
    if predicted:
        parts.append(
            "dry-run (prediccion, el cierre real FALLARIA bloqueante): "
            + "; ".join(predicted)
        )
    if excluded:
        parts.append(
            "dry-run (prediccion, el cierre real EXCLUIRIA con WARN): "
            + "; ".join(excluded)
        )
    return StepResult(
        name="write_loop_execution_targets",
        status="WARN",
        detail=" | ".join(parts),
    )


def _is_government_round(row: dict) -> bool:
    """True si `row` es una ronda de GOBIERNO del scorecard (WOT-2026-040g).

    Una ronda de gobierno porta `phase` y/o `loop_id` (los escribe
    `run_loop_round`/`_cmd_loop_round`); el trafico exploratorio del smoke y la
    ronda 0 `premise_check` de `run_pipeline` los dejan en None. Se acepta
    cualquiera de los dos para no depender de un unico campo.
    """
    return row.get("event") == "ronda" and bool(row.get("loop_id") or row.get("phase"))


def _at_or_after(ts: datetime, window_start: datetime) -> bool:
    """Compara ``ts >= window_start`` tolerando mezcla naive/aware.

    Un scorecard puede traer `ts` con offset y un `window_start` naive (o al
    reves); comparar directamente lanzaria `TypeError`. Se normaliza quitando
    la zona a AMBOS antes de comparar -- es un filtro de VENTANA, no una
    medida de instante absoluto.
    """

    def _naive(dt: datetime) -> datetime:
        return dt.replace(tzinfo=None)

    return _naive(ts) >= _naive(window_start)


def find_non_attributable_government_rounds(
    scorecard_rows: list[dict],
    window_start: datetime | None = None,
) -> list[dict]:
    """Rondas de gobierno SIN ``session_id``: no atribuibles al cruce 2.5.i.

    WOT-2026-040g, DoD (d). Una ronda de gobierno con `session_id=None` no
    cruza con el manifest del scratch por sesion, asi que 2.5.i no puede
    resolverla; el cierre debe REPORTARLA, nunca esconderla tras un SKIP
    agregado silencioso.

    Before: `scorecard_rows` son filas del scorecard unificado; `window_start`
        (opcional) acota a la sesion que se cierra.
    During: filtra por (evento de gobierno) Y (`session_id` ausente) Y (dentro
        de la ventana si esta se conoce). Una `ts` ilegible NO excluye: no poder
        probar que la fila es ajena no es prueba de que lo sea.
    After: la lista de filas no atribuibles (posiblemente vacia). Pura: sin
        I/O, sin efectos.
    """
    out: list[dict] = []
    for row in scorecard_rows:
        if not _is_government_round(row):
            continue
        if row.get("session_id"):
            continue
        if window_start is not None:
            ts = _parse_timestamp(str(row.get("ts", "")))
            if ts is not None and not _at_or_after(ts, window_start):
                continue
        out.append(row)
    return out


def _step_report_non_attributable_rounds(
    project_root: Path,
    window_start: datetime | None,
) -> StepResult:
    """Reporta rondas de gobierno SIN ``session_id`` (WOT-2026-040g, DoD (d)).

    INFORMATIVO, no bloqueante (misma regla que el Bloque 2.5.i del cierre):
    una ronda no atribuible NO invalida el cierre, pero debe quedar VISIBLE. El
    PUBLISHER de la fila es el despacho (`ensemble_dispatch.py`), que desde este
    ticket hereda el `session_id` por defecto; este paso es el CONSUMIDOR que
    rompe el silencio cuando el default no hubo (scratch ausente/vacio).

    Before: `project_root` es el repo_destino; `window_start` la ventana de la
        sesion (puede ser None).
    During: lee el scorecard unificado via `_read_scorecard` (import lazy de
        `scripts.ensemble_dispatch`) y aisla las rondas de gobierno no
        atribuibles (`find_non_attributable_government_rounds`). Un scorecard
        ilegible o un import fallido degrada a SKIP, nunca a FAIL. READ-ONLY:
        corre igual en `--dry-run`, no muta el arbol.
    After: PASS con "0" si no hay ninguna; WARN (no bloqueante) con el recuento
        y las fases/loops afectados si las hay. Nunca lanza.
    """
    name = "non_attributable_rounds"
    try:
        from scripts.ensemble_dispatch import _read_scorecard
    except ImportError:
        return StepResult(
            name=name,
            status="SKIP",
            detail="ensemble_dispatch no importable; cruce 2.5.i no verificable",
        )
    try:
        rows, _sha = _read_scorecard(project_root)
    except OSError as exc:
        return StepResult(name=name, status="SKIP", detail=f"scorecard ilegible: {exc}")
    orphans = find_non_attributable_government_rounds(rows, window_start)
    if not orphans:
        return StepResult(
            name=name,
            status="PASS",
            detail="0 rondas de gobierno sin session_id",
        )
    labels = sorted({str(o.get("loop_id") or o.get("phase") or "?") for o in orphans})
    shown = ", ".join(labels[:8])
    if len(labels) > 8:
        shown += f" (+{len(labels) - 8} mas)"
    return StepResult(
        name=name,
        status="WARN",
        detail=(
            f"{len(orphans)} ronda(s) de gobierno SIN session_id: no "
            "atribuibles al cruce 2.5.i (manifest x scorecard); "
            f"loops/fases: {shown}"
        ),
    )


def _step_process_improvement_coverage(
    project_root: Path,
    steps_so_far: list[StepResult],
) -> StepResult:
    """WOT-2026-104e: ¿este cierre tuvo WARN sin ninguna propuesta 2.5.j?

    Before: `steps_so_far` es la lista de StepResult ya acumulados en este
        mismo run_closeout (ANTES de `_step_archive_execution_log`, que
        rota el fichero -- este paso DEBE correr antes de esa rotacion).
    During: cuenta cuantos steps previos de ESTE cierre son WARN. Si hay al
        menos uno, busca en el execution_log.md VIVO (su ambito ya queda
        acotado por su propio ciclo de vida de sesion) el marcador
        `PROCESS_IMPROVEMENT_TAG` o `PROCESS_IMPROVEMENT_NO_FINDINGS_MARKER`.
    After: PASS si no hubo WARN previos (nada que exigir), o si el marcador
        aparece. WARN `POSIBLE_2.5J_RUBBER_STAMP` si hubo WARN previos y
        ninguno de los dos marcadores aparece. Nunca bloquea (FAIL): misma
        severidad informativa que `non_attributable_rounds`.

    Limite declarado (misma clase que `check_process_decision_search`): mide
    FORMA (hubo WARN Y no hay marcador), nunca SEMANTICA (si la propuesta
    registrada tiene calidad). No juzga el contenido, solo su presencia.
    """
    name = "process_improvement_coverage"
    warn_names = [s.name for s in steps_so_far if s.status == "WARN"]
    if not warn_names:
        return StepResult(
            name=name,
            status="PASS",
            detail="0 WARN previos en este cierre; nada que exigir a 2.5.j",
        )
    elog = project_root / EXECUTION_LOG_REL
    try:
        log_text = elog.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""
    searchable = _PROCESS_IMPROVEMENT_FENCE_RE.sub("", log_text)
    if _PROCESS_IMPROVEMENT_TAG_RE.search(
        searchable
    ) or _PROCESS_IMPROVEMENT_NO_FINDINGS_RE.search(searchable):
        return StepResult(
            name=name,
            status="PASS",
            detail=(
                f"{len(warn_names)} WARN previos ({', '.join(warn_names)}); "
                "marcador 2.5.j presente en execution_log.md"
            ),
        )
    return StepResult(
        name=name,
        status="WARN",
        detail=(
            "POSIBLE_2.5J_RUBBER_STAMP: "
            f"{len(warn_names)} WARN previos ({', '.join(warn_names)}) sin "
            f"ningun '{PROCESS_IMPROVEMENT_TAG}' ni "
            "'2.5.j: sin_hallazgos_declarado -- <justificacion>' (no vacia) "
            "en execution_log.md. Registra una propuesta 2.5.j (prompts/"
            "orchestrator_session_close_full_audit.md, sub-bloque 2.5.j) o el "
            "marcador explicito de sin-hallazgos con su motivo antes de "
            "archivar el log. LIMITE DECLARADO (ronda 2 DBL-4, hallazgo "
            "real kilo_deepseek BA07): este paso SOLO lee execution_log.md; "
            "2.5.j aun no tiene productor cableado en ningun prompt que "
            "mande escribir el marcador ahi, ni en backlog.md/"
            "observations.jsonl -- es deuda declarada, no silenciada."
        ),
    )


def _step_write_loop_execution_targets(
    project_root: Path,
    ticket_ids: list[str],
    window_start: datetime | None,
    dry_run: bool,
) -> StepResult:
    """Write `.agent/collaboration/loop_execution_targets.txt` self-running.

    WOT-2026-045a. Closes the productor gap: today nobody writes this file by
    code, so `check_loop_execution` (via `prepush_check.py:848`) always sees
    either a hand-maintained file or none, and a flight that ran and one that
    did not produce the identical SKIP observable. This writer derives the
    file from the SAME ticket resolution the closeout already trusts
    (`_resolve_tickets`), so the scope is never self-declared by a human.

    WOT-2026-060k: after writing (or deleting) the file, commit it to git so
    that `_step_prepush_check` (the next step in `run_closeout`) does not see
    a dirty tree caused by the writer itself.  The prepush gate would block
    on uncommitted ``loop_execution_targets.txt`` because it is NOT in
    ``EXPECTED_CLOSEOUT_RUNTIME_ARTIFACTS``; committing is the order fix, not
    an allowlist relaxation.

    Before: ``project_root`` is the repo_destino; ``ticket_ids`` is the
        resolved list from `_resolve_tickets` (called immediately before this
        step in `run_closeout`); ``window_start`` is the flight window from
        `_resolve_session_window` (called one line earlier still); ``dry_run``
        mirrors the flag every other mutating step in this module receives
        (`_step_cleanup_builder_session`, `_step_git_clean`, the `_step_archive_*`
        family, ...).
    During: WOT-2026-045a review (defecto 2): when ``dry_run`` is True, this
        step performs NO filesystem I/O at all -- it does not run `git log`
        and does not touch the targets file, matching the module's unanimous
        pattern (every other mutating step short-circuits to SKIP before any
        write) and the module docstring's promise (`:26`) that `git status
        --short` stays clean after `--dry-run`. Otherwise, for each ticket,
        runs `git log --format=%H --grep=<ticket_id> --fixed-strings` (plus
        `--since=<window_start ISO>` when the window is known) with
        `cwd=<motor_root>` via `subprocess.run` (never `$?` after a pipe).
        Each ticket produces ONE line, the one of its LAST commit
        (WOT-2026-143a: `_ticket_tip_sha`; no maximal unico => FAIL bloqueante).
        Resolves `deliverable_type` per ticket via
        `_resolve_deliverable_type_for_ticket`. If `motor_root` cannot be
        resolved (`runtime.motor_link` unavailable or no link), the step is a
        no-op SKIP: git log has no root to run against.
    After: In dry-run, always returns SKIP with detail "Skipped in dry-run
        mode" and the file is left untouched (created, deleted, or absent --
        whatever state it was already in). Otherwise: if at least one commit
        line was produced, writes the whole file (never appends) with one
        `<sha> <deliverable_type> source=session-close` line per TICKET
        (WOT-2026-058o: procedencia del escritor legitimo estampada en la
        propia linea), commits it, and returns PASS. If zero
        tickets or zero matching commits exist, deletes the file if present
        (so the consumer's `if not targets_file.exists()` branch fires),
        commits the deletion, and returns PASS with a "nothing to declare"
        detail. Never raises: git failures degrade to SKIP with the stderr
        detail recorded.
    """
    name = "write_loop_execution_targets"
    if dry_run:
        return _dry_run_targets_prediction(project_root, ticket_ids)

    setup = _resolve_writer_setup(project_root, window_start)
    if isinstance(setup, StepResult):
        return setup

    targets_path = project_root / LOOP_EXECUTION_TARGETS_REL
    lines: list[str] = []
    worst_status = "PASS"
    detail_parts: list[str] = []

    for ticket_id in ticket_ids:
        res = _process_ticket_targets(
            ticket_id,
            project_root,
            setup.motor_root,
            setup.extract_prefix_fn,
            setup.resolve_prefix_fn,
            setup.since_args,
        )
        if res.status == "SKIP":
            return StepResult(name=name, status="SKIP", detail=res.detail)
        if res.status == "FAIL":
            worst_status = "FAIL"
            detail_parts.append(res.detail)
            continue
        if res.status == "WARN":
            if worst_status != "FAIL":
                worst_status = "WARN"
            detail_parts.append(res.detail)
            continue
        lines.extend(res.lines)
        if res.detail:
            detail_parts.append(res.detail)

    result = _finalize_targets_result(
        name,
        lines,
        ticket_ids,
        worst_status,
        detail_parts,
        targets_path,
        setup.window_detail,
    )
    return _commit_targets_result_or_skip(
        name, result, project_root, targets_path, lines
    )


def _commit_targets_result_or_skip(
    name: str,
    result: StepResult,
    project_root: Path,
    targets_path: Path,
    lines: list[str],
) -> StepResult:
    """WOT-2026-060k: commit the targets file so the next prepush_check does
    not see a dirty tree caused by the writer itself. Commits on write and on
    delete; if git fails (no repo, no config, ...) degrade to SKIP.
    """
    if result.status not in ("PASS", "WARN"):
        return result
    git_err = _commit_targets_file(project_root, targets_path, lines)
    if not git_err:
        return result
    if result.status == "PASS":
        return StepResult(
            name=name,
            status="SKIP",
            detail=f"file written but git commit failed: {git_err}",
        )
    # If there was already a WARN/FAIL, preserve it but add git_err.
    result.detail = f"{result.detail}; git commit error: {git_err}"
    return result


def run_closeout(  # noqa: C901 - already complex, new step adds to it
    project_root: Path,
    dry_run: bool = False,
    skip_slow: bool = False,
    explicit_tickets: list[str] | None = None,
    skip_gates: bool = False,
    *,
    acting_thread: str | None = None,
    roster_path: str | None = None,
    registry_path: str | None = None,
    changes_log: str | None = None,
    latido_files: list[str] | None = None,
) -> int:
    """Run the full session closeout pipeline.

    Before: project_root is the repository root. latido_files (WOT-2026-153k) are the
    ROL=RUTA specs of the flight latidos (None = none passed; FLIGHT_LATIDO_FILES applies).
    During: Executes all closeout steps in order, collecting results.
    After: Returns exit code (0=success, 1=blocking failure).

    WOT-2026-020i: skip_gates forwards --skip-gates to prepush_check so a
    blocking prepush failure no longer aborts the close (operator chose to close
    over pre-existing debt). Default False preserves blocking behavior.
    """
    report = CloseoutReport(dry_run=dry_run, skip_slow=skip_slow)
    _window_start, window_src = _resolve_session_window(project_root)
    report.session_start = window_src
    ticket_ids, ticket_src = _resolve_tickets(project_root, explicit_tickets)
    report.tickets = ticket_ids
    # WOT-2026-040e: una lista vacia tiene DOS significados y solo uno debe
    # bloquear. Antes se degradaban ambos a WARN, y como el exit code solo es 1
    # cuando el overall es FAIL (:1002-1003), un cierre que RECHAZO un
    # work_plan stale salia con exit 0 igual. Medido dos veces (2026-07-23 y
    # 2026-08-06): la segunda certifico CERO tickets mientras la sesion
    # entregaba 7 commits, y el WARN no lo detuvo.
    _resolved_stale = STALE_WORK_PLAN_MARKER in ticket_src
    if ticket_ids:
        _resolve_status = "PASS"
    elif _resolved_stale:
        _resolve_status = "FAIL"
    else:
        # WOT-2026-067y: read events early so _check_bus_vacio knows
        # whether the bus is truly empty (planning-only session → PASS).
        _events = _read_events(project_root)
        _resolve_status = _check_bus_vacio(
            project_root,
            _window_start,
            events_empty=len(_events) == 0,
        )
    # WOT-2026-040e (ampliacion): cuando el cierre cae en BUS VACIO (commits
    # productivos + 0 eventos), medir TAMBIEN la segunda superficie de
    # proyeccion (execution_log.md) y anexarla al diagnostico. No cambia el
    # veredicto: lo documenta.
    _detail = _resolve_tickets_detail(
        ticket_src,
        ticket_ids,
        status=_resolve_status,
        stale=_resolved_stale,
        project_root=project_root,
        window_start=_window_start,
    )
    report.steps.append(
        StepResult(
            name="resolve_tickets",
            status=_resolve_status,
            detail=_detail,
            # `blocking` cuando hubo RECHAZO o BUS VACIO: `overall_status` escala
            # a FAIL unicamente si el paso que falla es blocking (WOT-2026-013m).
            # Un cierre de mantenimiento (WARN) no es blocking y sigue saliendo 0.
            blocking=_resolved_stale or (_resolve_status == "FAIL" and not ticket_ids),
        )
    )
    report.steps.append(
        _step_write_loop_execution_targets(
            project_root, ticket_ids, _window_start, dry_run
        )
    )
    # WOT-2026-040g: rompe el silencio del cruce 2.5.i. Si algun despacho de
    # gobierno quedo sin session_id (scratch ausente), se REPORTA aqui en vez de
    # degradarse a SKIP agregado. No bloquea el cierre.
    report.steps.append(
        _step_report_non_attributable_rounds(project_root, _window_start)
    )
    # WOT-2026-040w: wire write_decision_record for flights that stopped without
    # commits. Without this, the handoff committed check (prepush) rejects the
    # closeout because the working tree is dirty (decision files written but not
    # committed) or there is no commit to audit (F7: work in limbo).
    if ticket_ids and not dry_run:
        decision_records = _step_write_decision_records(project_root, ticket_ids)
        if decision_records is not None:
            report.steps.append(decision_records)
    prepush = _step_prepush_check(project_root, dry_run, skip_gates=skip_gates)
    report.steps.append(prepush)
    if prepush.status == "FAIL":
        # Write report and exit early. Announce the report path to stderr (the
        # success path below prints the same to stdout): without this, a caller
        # like `agent_controller.py --session-close` sees exit 1 with NO console
        # output and cannot find where the failure detail was written.
        report_path = _generate_report(report, project_root)
        print(f"[closeout] Report (FAIL): {report_path}", file=sys.stderr)
        return 1
    roster = _step_roster_matches_acting_thread(
        project_root,
        dry_run,
        acting_thread=acting_thread,
        roster_path=roster_path,
        registry_path=registry_path,
        changes_log=changes_log,
    )
    report.steps.append(roster)
    if roster.status == "FAIL":
        report_path = _generate_report(report, project_root)
        print(f"[closeout] Report (FAIL): {report_path}", file=sys.stderr)
        return 1
    # WOT-2026-153k: the flight latidos must call the motor's alert mechanism (blocking
    # with a roster; N/A without one). Self-service detail: what fails, how to reproduce it.
    latido = _step_latido_alert_wiring(
        project_root, dry_run, roster_path=roster_path, latido_files=latido_files
    )
    report.steps.append(latido)
    if latido.status == "FAIL":
        report_path = _generate_report(report, project_root)
        print(f"[closeout] Report (FAIL): {report_path}", file=sys.stderr)
        return 1
    report.steps.append(
        _step_latido_parity(
            project_root, dry_run, roster_path=roster_path, latido_files=latido_files
        )
    )
    hilo_failed = _step_hilo_failed_detector(
        project_root,
        dry_run,
        registry_path=registry_path,
        roster_path=roster_path,
    )
    report.steps.append(hilo_failed)
    if hilo_failed.status == "FAIL":
        report_path = _generate_report(report, project_root)
        print(f"[closeout] Report (FAIL): {report_path}", file=sys.stderr)
        return 1
    # WOT-2026-143a: every non-debt loop target needs the receipt the integration
    # wrapper leaves; skipping the wrapper is caught here (barrier by absence).
    integration = _step_integration_receipts(project_root, dry_run)
    report.steps.append(integration)
    if integration.status == "FAIL":
        report_path = _generate_report(report, project_root)
        print(f"[closeout] Report (FAIL): {report_path}", file=sys.stderr)
        return 1
    # WOT-2026-136m: read-only drift check of the quota field index; never blocks.
    report.steps.append(
        _step_quota_index_drift(project_root, dry_run, roster_path=roster_path)
    )
    report.steps.append(_step_local_audit(project_root, dry_run))
    report.steps.append(_step_validate_ticket_prose(project_root, dry_run))
    events = _read_events(project_root)
    close_ts = _get_ticket_close_timestamps(events, ticket_ids)

    if not skip_slow:
        obs_results = _step_session_observations(
            ticket_ids, project_root, dry_run, close_ts
        )
        report.steps.extend(obs_results)
    else:
        report.steps.append(
            StepResult(
                name="observations_all",
                status="SKIP",
                detail="Skipped by --skip-slow",
            )
        )
    if not skip_slow:
        report.steps.append(_step_memory_consolidate(project_root, dry_run))
    else:
        report.steps.append(
            StepResult(
                name="memory_consolidate",
                status="SKIP",
                detail="Skipped by --skip-slow",
            )
        )
    # WOT-2026-089e: read-only trigger measurement of BOTH memory roots. It runs
    # after the consolidation (so it sees the rotated destination) and also in
    # dry-run; the motor L1 is never consolidated by a destination close.
    report.steps.append(_step_memory_health(project_root))
    report.steps.append(
        _step_upstream_learnings_ttl_impl(project_root, step_result_cls=StepResult)
    )
    report.steps.append(_step_cleanup_builder_session(project_root, dry_run))
    report.steps.append(_step_archive_collaboration(project_root, dry_run))
    report.steps.append(_step_archive_arranques(project_root, dry_run))
    report.steps.append(_step_purge_arranques_archive(project_root, dry_run))
    report.steps.append(_step_rotate_review_queue(project_root, dry_run))
    report.steps.append(_step_rotate_kilo_logs(project_root, dry_run))
    report.steps.append(_step_rotate_bitacora_vuelo(project_root, dry_run))
    report.steps.append(_step_archive_manager_feedback(project_root, dry_run, events))
    report.steps.append(_step_process_improvement_coverage(project_root, report.steps))

    report.steps.append(_step_archive_execution_log(project_root, dry_run))
    report.steps.append(_step_manifest_check(project_root))
    report.steps.append(_check_portability(project_root))
    try:
        from runtime.motor_link import resolve_motor_root

        motor_root = resolve_motor_root(project_root)
        if motor_root is not None:
            report.steps.append(_check_versioned_filenames(motor_root))
            report.steps.append(_step_verification_mode_off(motor_root, dry_run))
        else:
            report.steps.append(
                StepResult(
                    name="versioned_filenames",
                    status="SKIP",
                    detail="motor_root not resolvable; check skipped",
                )
            )
    except ImportError:
        report.steps.append(
            StepResult(
                name="versioned_filenames",
                status="SKIP",
                detail="runtime.motor_link not available; check skipped",
            )
        )
    report.steps.append(_step_git_clean(project_root, dry_run))
    report.steps.append(_step_mark_work_plan_certified(project_root, report, dry_run))

    # --- Generate report ---
    # Capture overall BEFORE emission: the signal must land strictly after the
    # report snapshot so its timestamp sits inside the NEXT session's window
    # (filter `dt >= window_start`), and a bus hiccup must never change the
    # exit code of a close that already passed its real gates.
    overall_status = report.overall_status
    report_path = _generate_report(report, project_root)
    # Dry-run writes to runtime/tmp/ (non-mutating, 7d28d2e); print the path
    # so operators and reviewers do not look at the stale canonical report.
    print(f"[closeout] Report ({overall_status}): {report_path}")

    # WOT-2026-058j: the closeout itself must leave a bus trace when it
    # resolved tickets from commits. A session delivered by direct commit
    # writes no events today, so the NEXT session's detection window comes up
    # empty, the fallback resolves the stale work_plan, and the guard refuses
    # to certify. Emit one non-transitional SESSION_CLOSE_RECORDED event per
    # ticket found in the window's commits, strictly AFTER report generation.
    # A red close emits nothing: a failed close leaves no closure signal. In
    # dry-run, nothing is emitted (the run must not mutate the tree).
    if overall_status != "FAIL" and not dry_run:
        report.steps.append(
            _emit_session_close_recorded(project_root, _window_start, overall_status)
        )

    report.steps.append(_step_archive_event_bus(project_root, dry_run))

    # Return code: 0 if overall is PASS or WARN, 1 if FAIL
    return 1 if overall_status == "FAIL" else 0


def main() -> int:
    """CLI entry point for session_closeout.py.

    Before: Parses command-line arguments.
    During: Validates project_root exists, then runs closeout pipeline.
    After: Returns exit code from run_closeout().
    """
    parser = argparse.ArgumentParser(
        description="Session Closeout Orchestrator - unified session close pipeline",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=None,
        help="Project root directory (default: cwd)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Generate report without executing destructive steps",
    )
    parser.add_argument(
        "--skip-slow",
        action="store_true",
        default=False,
        help="Skip memory consolidation and observation generation",
    )
    parser.add_argument(
        "--ticket",
        type=str,
        default=None,
        help="Explicit ticket ID to audit (e.g., WOT-2026-010a)",
    )
    parser.add_argument(
        "--tickets",
        type=str,
        default=None,
        help="Comma-separated ticket IDs to audit (e.g., WOT-2026-010a,WOT-2026-009g)",
    )
    parser.add_argument(
        "--skip-gates",
        action="store_true",
        default=False,
        help=(
            "WOT-2026-020i: forward --skip-gates to prepush_check so a blocking "
            "prepush failure does not abort the close (close over pre-existing debt)."
        ),
    )
    parser.add_argument(
        "--acting-thread",
        type=str,
        default=None,
        help="WOT-2026-136c: threadId of the acting session (who is closing).",
    )
    parser.add_argument(
        "--roster-path",
        type=str,
        default=None,
        help="WOT-2026-136c: explicit path to flight_roster.json.",
    )
    parser.add_argument(
        "--registry-path",
        type=str,
        default=None,
        help="WOT-2026-136c: explicit path to session_registry.json.",
    )
    parser.add_argument(
        "--changes-log",
        type=str,
        default=None,
        help="WOT-2026-136c: explicit path to roster_changes.jsonl.",
    )
    parser.add_argument(
        "--latido-file",
        action="append",
        default=None,
        metavar="ROL=RUTA",
        help=(
            "WOT-2026-153k: flight latido (coordinadora|supervisora) the closeout must "
            "check against the motor's alert mechanism; repeatable. FLIGHT_LATIDO_FILES "
            "applies when none is passed."
        ),
    )

    args = parser.parse_args()

    project_root = args.project_root or Path.cwd()
    project_root = project_root.resolve()

    if not project_root.exists():
        print(f"ERROR: project root does not exist: {project_root}", file=sys.stderr)
        return 1

    # Build explicit tickets list
    explicit_tickets: list[str] | None = None
    if args.ticket:
        explicit_tickets = [args.ticket]
    elif args.tickets:
        explicit_tickets = [t.strip() for t in args.tickets.split(",") if t.strip()]

    return run_closeout(
        project_root=project_root,
        dry_run=args.dry_run,
        skip_slow=args.skip_slow,
        explicit_tickets=explicit_tickets,
        skip_gates=args.skip_gates,
        acting_thread=args.acting_thread,
        roster_path=args.roster_path,
        registry_path=args.registry_path,
        changes_log=args.changes_log,
        latido_files=args.latido_file,
    )


if __name__ == "__main__":
    sys.exit(main())
