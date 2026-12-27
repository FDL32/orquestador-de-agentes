#!/usr/bin/env python3
"""Tests for session_closeout.py - session closeout orchestrator.

Tests cover:
(a) Session window resolution (with/without previous report, first-run fallback)
(b) Ticket resolution priority chain (explicit > detected > work_plan fallback)
(c) --skip-slow behavior (skips observations and memory consolidation)
(d) --dry-run behavior (generates report without executing destructive steps)
(e) Portability checks (absolute path detection, manifest validation)
(f) Report generation (correct structure, PASS/WARN/FAIL per step)
(g) CLI argument parsing
(h) prepush_check blocking behavior (early exit on failure)

Uses monkeypatch and tmp_path to isolate filesystem and subprocess calls.
No test mutates the real filesystem.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import scripts.session_closeout as session_closeout
from bus.event_bus import SESSION_CLOSE_RECORDED, EventBus
from scripts.closeout_steps.archival import (
    step_archive_collaboration as _step_archive_collaboration_impl,
)
from scripts.session_closeout import (
    DRY_RUN_REPORT_REL,
    REPORT_REL,
    STALE_WORK_PLAN_MARKER,
    CloseoutReport,
    StepResult,
    _check_bus_vacio,
    _check_portability,
    _check_versioned_filenames,
    _detect_tickets_in_window,
    _emit_session_close_recorded,
    _find_last_report_timestamp,
    _generate_report,
    _get_ticket_close_timestamps,
    _has_productive_commits,
    _read_events,
    _resolve_active_ticket,
    _resolve_session_window,
    _resolve_tickets,
    _run_script,
    _step_manifest_check,
    main,
    run_closeout,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_event(
    event_type: str,
    ticket_id: str,
    timestamp: str,
    sequence_number: int,
    payload: dict | None = None,
    actor: str = "BUILDER",
) -> dict:
    """Create a minimal event dict for testing."""
    return {
        "event_id": f"ev-{sequence_number:04d}",
        "event_type": event_type,
        "ticket_id": ticket_id,
        "actor": actor,
        "timestamp": timestamp,
        "payload": payload or {},
        "schema_version": "1.0",
        "sequence_number": sequence_number,
    }


def _write_events_file(project_root: Path, events: list[dict]) -> None:
    """Write events to the events.jsonl file."""
    events_dir = project_root / ".agent" / "runtime" / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    events_path = events_dir / "events.jsonl"
    with open(events_path, "w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def _write_report(project_root: Path, generated: str) -> None:
    """Write a session_close_report.md with a given Generated timestamp."""
    report_dir = project_root / ".agent" / "runtime" / "memory"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / "session_close_report.md"
    report_path.write_text(
        f"# Session Close Report\n\n**Generated:** {generated}\n\n## Summary\n\nTest report.\n",
        encoding="utf-8",
    )


def _write_work_plan(project_root: Path, ticket_id: str = "WP-2026-168") -> None:
    """Write a minimal work_plan.md with a given ticket ID."""
    wp_dir = project_root / ".agent" / "collaboration"
    wp_dir.mkdir(parents=True, exist_ok=True)
    wp_path = wp_dir / "work_plan.md"
    wp_path.write_text(
        f"# Work Plan\n\n## Metadata\n- **ID:** {ticket_id}\n- **Estado:** APPROVED\n",
        encoding="utf-8",
    )


def _generated_report_path(project_root: Path, *, dry_run: bool) -> Path:
    """Return the report path for the requested closeout mode."""
    return project_root / (DRY_RUN_REPORT_REL if dry_run else REPORT_REL)


def test_run_script_exports_agent_project_root(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Child scripts receive the canonical destination root explicitly."""
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("scripts.session_closeout.subprocess.run", fake_run)
    monkeypatch.setattr(
        "runtime.motor_link.resolve_motor_script",
        lambda project_root, script_name: tmp_path / script_name,
    )

    _run_script("memory_consolidate.py", ["--apply"], tmp_path)

    assert captured["cwd"] == str(tmp_path)
    assert captured["env"]["AGENT_PROJECT_ROOT"] == str(tmp_path.resolve())


def test_run_script_captures_high_utf8_output_without_decode_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """WOT-2026-010w: run_script must decode child output as UTF-8, not the
    Windows default (cp1252). A script that prints an em dash (U+2014, a high
    byte under cp1252) used to raise UnicodeDecodeError and abort --session-close.
    This runs the REAL subprocess (no mock) so the encoding fix is exercised."""
    script = tmp_path / "emits_emdash.py"
    # The child writes UTF-8 bytes straight to its stdout buffer, simulating a
    # closeout script that emits non-ASCII (em dash U+2014, curly quotes). The
    # parent (run_script) must decode these as UTF-8, not the Windows cp1252
    # default which raised UnicodeDecodeError and aborted --session-close.
    script.write_text(
        "import sys\n"
        'sys.stdout.buffer.write("plan \\u2014 done \\u201cok\\u201d\\n"'
        ".encode('utf-8'))\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "runtime.motor_link.resolve_motor_script",
        lambda project_root, script_name: script,
    )

    # Must not raise UnicodeDecodeError; output is captured as UTF-8 text.
    result = _run_script("emits_emdash.py", [], tmp_path)

    assert result.returncode == 0
    assert isinstance(result.stdout, str)
    assert "—" in result.stdout  # the em dash survived the UTF-8 round-trip


class TestFindLastReportTimestamp:
    """Tests for session window resolution from last report."""

    def test_no_report_returns_none(self, tmp_path: Path) -> None:
        """When no report exists, returns None."""
        assert _find_last_report_timestamp(tmp_path) is None

    def test_report_exists_returns_timestamp(self, tmp_path: Path) -> None:
        """When report exists, parses the Generated timestamp."""
        _write_report(tmp_path, "2026-05-27 00:00:00 UTC")
        result = _find_last_report_timestamp(tmp_path)
        assert result == "2026-05-27 00:00:00 UTC"

    def test_malformed_report_returns_none(self, tmp_path: Path) -> None:
        """When report has no Generated line, returns None."""
        report_dir = tmp_path / ".agent" / "runtime" / "memory"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "session_close_report.md").write_text(
            "# No generated line here\n", encoding="utf-8"
        )
        assert _find_last_report_timestamp(tmp_path) is None


class TestResolveSessionWindow:
    """Tests for session window resolution."""

    def test_first_run_uses_first_event(self, tmp_path: Path) -> None:
        """When no report exists, falls back to first event timestamp."""
        events = [
            _make_event("STATE_CHANGED", "WP-2026-168", "2026-05-29T09:00:00+00:00", 1),
            _make_event("BUILDER_EXIT", "WP-2026-168", "2026-05-29T10:00:00+00:00", 2),
        ]
        _write_events_file(tmp_path, events)
        dt, src = _resolve_session_window(tmp_path)
        assert dt is not None
        assert dt.year == 2026
        assert dt.month == 5
        assert dt.day == 29
        assert "first event" in src

    def test_existing_report_takes_precedence(self, tmp_path: Path) -> None:
        """When both report and events exist, report timestamp wins."""
        _write_report(tmp_path, "2026-05-28 12:00:00 UTC")
        events = [
            _make_event("STATE_CHANGED", "WP-2026-168", "2026-05-29T09:00:00+00:00", 1),
        ]
        _write_events_file(tmp_path, events)
        dt, src = _resolve_session_window(tmp_path)
        assert dt is not None
        assert "last report" in src

    def test_no_events_no_report(self, tmp_path: Path) -> None:
        """When neither report nor events exist, returns None."""
        dt, src = _resolve_session_window(tmp_path)
        assert dt is None
        assert "no events" in src


class TestDetectTicketsInWindow:
    """Tests for ticket detection from events within session window."""

    def test_filters_by_timestamp(self) -> None:
        """Only tickets with events after window_start are returned."""
        events = [
            _make_event("STATE_CHANGED", "WP-2026-160", "2026-05-20T10:00:00+00:00", 1),
            _make_event("STATE_CHANGED", "WP-2026-167", "2026-05-29T08:00:00+00:00", 2),
            _make_event("BUILDER_EXIT", "WP-2026-168", "2026-05-29T09:00:00+00:00", 3),
        ]
        from datetime import datetime, timezone

        window = datetime(2026, 5, 29, tzinfo=timezone.utc)
        result = _detect_tickets_in_window(events, window)
        assert "WP-2026-160" not in result
        assert "WP-2026-167" in result
        assert "WP-2026-168" in result

    def test_no_window_returns_all(self) -> None:
        """When window_start is None, all ticket IDs are returned."""
        events = [
            _make_event("STATE_CHANGED", "WP-2026-160", "2026-05-20T10:00:00+00:00", 1),
            _make_event("BUILDER_EXIT", "WP-2026-168", "2026-05-29T09:00:00+00:00", 2),
        ]
        result = _detect_tickets_in_window(events, None)
        assert result == ["WP-2026-160", "WP-2026-168"]

    def test_deduplicates_tickets(self) -> None:
        """Multiple events for the same ticket yield only one entry."""
        events = [
            _make_event("STATE_CHANGED", "WP-2026-168", "2026-05-29T09:00:00+00:00", 1),
            _make_event("BUILDER_EXIT", "WP-2026-168", "2026-05-29T10:00:00+00:00", 2),
        ]
        result = _detect_tickets_in_window(events, None)
        assert result == ["WP-2026-168"]


class TestResolveTickets:
    """Tests for ticket resolution priority chain."""

    def test_explicit_tickets_win(self, tmp_path: Path) -> None:
        """Explicit CLI tickets take highest priority."""
        _write_work_plan(tmp_path, "WP-2026-100")
        events = [
            _make_event("STATE_CHANGED", "WP-2026-168", "2026-05-29T09:00:00+00:00", 1),
        ]
        _write_events_file(tmp_path, events)
        tickets, src = _resolve_tickets(tmp_path, ["WP-2026-999"])
        assert tickets == ["WP-2026-999"]
        assert "explicit" in src

    def test_detected_fallback(self, tmp_path: Path) -> None:
        """When no explicit tickets, detected from events window."""
        _write_work_plan(tmp_path, "WP-2026-100")
        events = [
            _make_event("STATE_CHANGED", "WP-2026-168", "2026-05-29T09:00:00+00:00", 1),
        ]
        _write_events_file(tmp_path, events)
        tickets, src = _resolve_tickets(tmp_path, None)
        assert "WP-2026-168" in tickets
        assert "detected" in src

    def test_work_plan_fallback(self, tmp_path: Path) -> None:
        """When no events in window, falls back to work_plan active ticket.

        WOT-2026-040e narrowed this: the fallback is still the right answer for
        a maintenance session (no flight, nothing in the bus), which is what
        this case covers -- no events file at all.
        """
        _write_work_plan(tmp_path, "WP-2026-168")
        # No events file
        tickets, src = _resolve_tickets(tmp_path, None)
        assert tickets == ["WP-2026-168"]
        assert "fallback" in src

    def test_stale_work_plan_pointing_at_closed_ticket_is_refused(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-040e: the fallback must not certify an already-closed ticket.

        Measured twice (2026-07-23 and 2026-07-25), both times resolving to the
        same stale WOT-2026-026k: a flight ran in a worktree without writing
        state, the session window came up empty, and the closeout fell back to a
        work_plan.md left over from a session days earlier. It then reported
        seventeen green steps for a ticket that belonged to somebody else's
        flight and had been closed on the 21st.

        The discriminator is evidence, not trust: a ticket the bus already
        recorded as terminal cannot be the ticket this session is closing.
        """
        _write_work_plan(tmp_path, "WP-2026-168")
        _write_events_file(
            tmp_path,
            [
                _make_event(
                    "STATE_CHANGED",
                    "WP-2026-168",
                    "2026-05-01T09:00:00+00:00",
                    1,
                    payload={"to_state": "COMPLETED"},
                ),
            ],
        )
        # A report generated AFTER those events puts them outside this session's
        # window -- which is precisely the shape of the incident: the flight ran
        # days ago, this session detects nothing, and the fallback fires.
        _write_report(tmp_path, "2026-06-01 00:00:00 UTC")

        tickets, src = _resolve_tickets(tmp_path, None)

        assert tickets == []
        assert "stale" in src.lower()
        # The diagnostic must name the offending ticket: a closeout that refuses
        # without saying which ticket it refused is not self-service.
        assert "WP-2026-168" in src

    def test_042f_archived_in_backlog_is_refused_even_with_an_empty_bus(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-042f: el BACKLOG tambien es evidencia, no solo el bus.

        El guard de WOT-2026-040e solo consulta el bus. MEDIDO EN VIVO
        2026-07-27, tercera ocurrencia del mismo incidente: el dry-run del cierre
        resolvio ``['WOT-2026-026k']`` -- cerrado el 21-jul y ya archivado -- y
        reconciliar el bus NO lo arreglo, porque el bus NUNCA tuvo un solo evento
        de ese ticket (`grep 026k` sobre events.jsonl y todo el archive: 0 hits).
        El guard preguntaba a una fuente que no sabia, obtenia "no" y certificaba
        historia falsa sobre el vuelo de otra sesion.

        La evidencia que SI existia estaba en `_archive/backlog_done.md`. Este
        test fija que se consulte: bus vacio + fila en el historico -> RECHAZO.

        Mutation: sin la consulta al historico, el fallback vuelve a certificar.
        """
        _write_work_plan(tmp_path, "WOT-2026-026k")
        # Sin fichero de eventos EN ABSOLUTO: es la forma exacta del incidente.
        collab = tmp_path / ".agent" / "collaboration" / "_archive"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "backlog_done.md").write_text(
            "# Backlog -- historico\n\n"
            "| Ticket | Estado | Nota |\n"
            "|--------|--------|------|\n"
            "| WOT-2026-026k | completed | cerrado 2026-07-21 (commit 90ae7a5) |\n",
            encoding="utf-8",
        )

        tickets, src = _resolve_tickets(tmp_path, None)

        assert tickets == [], (
            "el cierre certifico un ticket que el HISTORICO declara cerrado: el "
            "guard solo mira el bus y el bus no sabia nada (regresion de "
            "WOT-2026-042f)"
        )
        assert "WOT-2026-026k" in src, "el diagnostico debe nombrar el ticket"

    def test_042f_a_live_ticket_absent_from_history_still_falls_back(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-042f anti-falso-positivo: solo se rechaza lo ARCHIVADO.

        Contrapartida obligatoria del test anterior: una sesion de mantenimiento
        legitima (sin vuelo, sin eventos, ticket vivo) DEBE seguir resolviendo por
        fallback. Sin este test, el fix de 042f podria bloquear todo cierre.
        """
        _write_work_plan(tmp_path, "WOT-2026-999z")
        collab = tmp_path / ".agent" / "collaboration" / "_archive"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "backlog_done.md").write_text(
            "# Backlog -- historico\n\n"
            "| Ticket | Estado | Nota |\n"
            "|--------|--------|------|\n"
            "| WOT-2026-026k | completed | otro ticket, no el activo |\n",
            encoding="utf-8",
        )

        tickets, src = _resolve_tickets(tmp_path, None)

        assert tickets == ["WOT-2026-999z"], (
            "un ticket VIVO ausente del historico debe seguir resolviendo por "
            "fallback: el fix de 042f no puede bloquear cierres legitimos"
        )
        assert "fallback" in src

    def test_fallback_still_works_for_a_live_ticket(self, tmp_path: Path) -> None:
        """WOT-2026-040e anti-false-positive: only TERMINAL tickets are refused.

        A work_plan whose ticket is genuinely in flight but produced no events
        inside the session window is the legitimate fallback case. Refusing it
        too would trade a false green for a false red.
        """
        _write_work_plan(tmp_path, "WP-2026-168")
        _write_events_file(
            tmp_path,
            [
                _make_event(
                    "STATE_CHANGED",
                    "WP-2026-168",
                    "2026-05-01T09:00:00+00:00",
                    1,
                    payload={"to_state": "IN_PROGRESS"},
                ),
            ],
        )
        _write_report(tmp_path, "2026-06-01 00:00:00 UTC")

        tickets, src = _resolve_tickets(tmp_path, None)

        assert tickets == ["WP-2026-168"]
        assert "fallback" in src

    def test_no_tickets_found(self, tmp_path: Path) -> None:
        """When nothing available, returns empty list."""
        tickets, src = _resolve_tickets(tmp_path, None)
        assert tickets == []
        assert "no tickets" in src


class TestResolveActiveTicket:
    """Tests for active ticket resolution from work_plan.md."""

    def test_parses_ticket_id(self, tmp_path: Path) -> None:
        """Correctly extracts ticket ID from work_plan.md."""
        _write_work_plan(tmp_path, "WP-2026-168")
        assert _resolve_active_ticket(tmp_path) == "WP-2026-168"

    def test_parses_suffixed_ticket_id(self, tmp_path: Path) -> None:
        """Correctly extracts suffixed ticket IDs from work_plan.md."""
        _write_work_plan(tmp_path, "WT-2026-234a")
        assert _resolve_active_ticket(tmp_path) == "WT-2026-234a"

    def test_no_work_plan(self, tmp_path: Path) -> None:
        """Returns None when work_plan.md doesn't exist."""
        assert _resolve_active_ticket(tmp_path) is None


class TestGetTicketCloseTimestamps:
    """Tests for extracting close timestamps from events."""

    def test_finds_completed_state(self) -> None:
        """Finds STATE_CHANGED with to_state=COMPLETED."""
        events = [
            _make_event(
                "STATE_CHANGED",
                "WP-2026-168",
                "2026-05-29T10:00:00+00:00",
                1,
                payload={"from_state": "READY_TO_CLOSE", "to_state": "COMPLETED"},
            ),
        ]
        result = _get_ticket_close_timestamps(events, ["WP-2026-168"])
        assert result["WP-2026-168"] == "2026-05-29T10:00:00+00:00"

    def test_ignores_non_terminal(self) -> None:
        """Ignores STATE_CHANGED events that don't reach terminal state."""
        events = [
            _make_event(
                "STATE_CHANGED",
                "WP-2026-168",
                "2026-05-29T10:00:00+00:00",
                1,
                payload={"from_state": "IN_PROGRESS", "to_state": "READY_FOR_REVIEW"},
            ),
        ]
        result = _get_ticket_close_timestamps(events, ["WP-2026-168"])
        assert "WP-2026-168" not in result


class TestCheckPortability:
    """Tests for absolute path detection in portable files."""

    def test_clean_paths_pass(self, tmp_path: Path) -> None:
        """No absolute paths returns PASS."""
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "readme.md").write_text(
            "# Hello\nSome relative text.\n", encoding="utf-8"
        )
        result = _check_portability(tmp_path)
        assert result.status == "PASS"

    def test_absolute_path_warns(self, tmp_path: Path) -> None:
        """Absolute home path in markdown triggers WARN."""
        home = Path.home()
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "readme.md").write_text(
            f"# Config\nPath is {home}/something\n", encoding="utf-8"
        )
        result = _check_portability(tmp_path)
        assert result.status == "WARN"
        assert "readme.md:2" in result.detail

    def test_no_scan_dirs_pass(self, tmp_path: Path) -> None:
        """When scan dirs don't exist, returns PASS."""
        result = _check_portability(tmp_path)
        assert result.status == "PASS"


class TestGenerateReport:
    """Tests for report generation."""

    def test_creates_report_file(self, tmp_path: Path) -> None:
        """Report file is created at the expected path."""
        report = CloseoutReport(
            session_start="from first event",
            tickets=["WP-2026-168"],
            steps=[StepResult(name="test_step", status="PASS", detail="ok")],
        )
        path = _generate_report(report, tmp_path)
        assert path.exists()
        content = path.read_text(encoding="utf-8")
        assert "Session Close Report" in content
        assert "WP-2026-168" in content
        assert "test_step" in content
        assert "PASS" in content

    def test_report_shows_dry_run(self, tmp_path: Path) -> None:
        """Dry run mode is reflected in the report."""
        report = CloseoutReport(dry_run=True)
        path = _generate_report(report, tmp_path)
        content = path.read_text(encoding="utf-8")
        assert "**Dry Run:** Yes" in content

    def test_overall_status_fail(self, tmp_path: Path) -> None:
        """Overall status is FAIL when any blocking step fails."""
        report = CloseoutReport(
            steps=[
                StepResult(name="step1", status="PASS"),
                StepResult(name="step2", status="FAIL", blocking=True),
            ]
        )
        path = _generate_report(report, tmp_path)
        content = path.read_text(encoding="utf-8")
        assert "Overall: FAIL" in content

    def test_overall_status_warn(self, tmp_path: Path) -> None:
        """Overall status is WARN when no failures but warnings exist."""
        report = CloseoutReport(
            steps=[
                StepResult(name="step1", status="PASS"),
                StepResult(name="step2", status="WARN"),
            ]
        )
        path = _generate_report(report, tmp_path)
        content = path.read_text(encoding="utf-8")
        assert "Overall: WARN" in content


class TestCloseoutReportOverallStatus:
    """Tests for the CloseoutReport.overall_status property."""

    def test_all_pass(self) -> None:
        report = CloseoutReport(steps=[StepResult(name="a", status="PASS")])
        assert report.overall_status == "PASS"

    def test_warning_gives_warn(self) -> None:
        report = CloseoutReport(
            steps=[
                StepResult(name="a", status="PASS"),
                StepResult(name="b", status="WARN"),
            ]
        )
        assert report.overall_status == "WARN"

    def test_blocking_failure_gives_fail(self) -> None:
        """A FAILED step that is blocking=True yields FAIL."""
        report = CloseoutReport(
            steps=[
                StepResult(name="a", status="PASS"),
                StepResult(name="b", status="FAIL", blocking=True),
            ]
        )
        assert report.overall_status == "FAIL"

    def test_non_blocking_failure_gives_warn(self) -> None:
        """WOT-2026-013m: a FAILED step that is blocking=False must NOT force FAIL.

        Before 013m, overall_status returned FAIL on ANY FAIL regardless of the
        blocking flag, so a non-blocking finding (e.g. versioned_filenames)
        tumbaba --session-close con exit 1. Now it degrades to WARN: informative,
        not blocking. This is the regression that fails without the fix.
        """
        report = CloseoutReport(
            steps=[
                StepResult(name="a", status="PASS"),
                StepResult(name="versioned_filenames", status="FAIL", blocking=False),
            ]
        )
        assert report.overall_status == "WARN"

    def test_blocking_fail_wins_over_non_blocking_fail(self) -> None:
        """If any blocking step fails, overall is FAIL even amid non-blocking fails."""
        report = CloseoutReport(
            steps=[
                StepResult(name="a", status="FAIL", blocking=False),
                StepResult(name="b", status="FAIL", blocking=True),
            ]
        )
        assert report.overall_status == "FAIL"

    def test_empty_steps(self) -> None:
        report = CloseoutReport()
        assert report.overall_status == "PASS"


# ---------------------------------------------------------------------------
# Test: run_closeout integration (with mocked subprocess)
# ---------------------------------------------------------------------------


class TestRunCloseout:
    """Integration tests for run_closeout with mocked subprocess calls."""

    def _mock_run_success(self, *args, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=[], returncode=0, stdout="ok", stderr=""
        )

    def test_skip_gates_is_forwarded_to_prepush_check(self, tmp_path: Path) -> None:
        """WOT-2026-020i: run_closeout(skip_gates=True) must forward --skip-gates
        to the prepush_check.py subprocess.

        Mutation: drop the `if skip_gates: prepush_args.append("--skip-gates")`
        in step_prepush_check and this test fails (the flag never reaches the
        subprocess).
        """
        _write_work_plan(tmp_path, "WP-2026-168")
        captured_args: dict[str, list[str]] = {}

        def _mock_run(script_name, args, project_root, timeout=120):
            if script_name == "prepush_check.py":
                captured_args["prepush"] = list(args)
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout="ok", stderr=""
            )

        with patch("scripts.session_closeout._run_script", side_effect=_mock_run):
            run_closeout(tmp_path, dry_run=False, skip_gates=True)

        assert "prepush" in captured_args, "prepush_check.py must have been invoked"
        assert "--skip-gates" in captured_args["prepush"], (
            "run_closeout(skip_gates=True) must forward --skip-gates to prepush_check"
        )

    def test_skip_gates_absent_by_default(self, tmp_path: Path) -> None:
        """Without skip_gates, --skip-gates must NOT reach prepush_check."""
        _write_work_plan(tmp_path, "WP-2026-168")
        captured_args: dict[str, list[str]] = {}

        def _mock_run(script_name, args, project_root, timeout=120):
            if script_name == "prepush_check.py":
                captured_args["prepush"] = list(args)
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout="ok", stderr=""
            )

        with patch("scripts.session_closeout._run_script", side_effect=_mock_run):
            run_closeout(tmp_path, dry_run=False)

        assert "--skip-gates" not in captured_args.get("prepush", [])

    def test_dry_run_generates_report(self, tmp_path: Path) -> None:
        """Dry-run mode writes an ignored preview, not the durable report."""
        _write_work_plan(tmp_path, "WP-2026-168")
        result = run_closeout(tmp_path, dry_run=True)
        assert result == 0
        report_path = _generated_report_path(tmp_path, dry_run=True)
        assert report_path.exists()
        assert not _generated_report_path(tmp_path, dry_run=False).exists()
        content = report_path.read_text(encoding="utf-8")
        assert "**Dry Run:** Yes" in content

    def test_skip_slow_skips_observations_and_consolidate(self, tmp_path: Path) -> None:
        """--skip-slow marks observations and consolidate as SKIP."""
        _write_work_plan(tmp_path, "WP-2026-168")

        with patch(
            "scripts.session_closeout._run_script", side_effect=self._mock_run_success
        ):
            result = run_closeout(tmp_path, dry_run=True, skip_slow=True)

        assert result == 0
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")
        assert "**Skip Slow:** Yes" in content
        assert "observations_all" in content
        assert "SKIP" in content

    def test_dry_run_marks_prepush_not_verified_not_skip(self, tmp_path: Path) -> None:
        """WOT-2026-040y: a dry-run must not emit a gate result that reads as PASS.

        The 2026-07-25 measurement: ``--session-close --dry-run`` returned SKIP for
        the blocking prepush gate *before running it*, and ``overall_status`` only
        inspects FAIL/WARN -- so a run that verified nothing aggregated to a literal
        ``PASS``. That is the exact invocation WOT-2026-040j used as closeout
        evidence. SKIP is indistinguishable from "checked and fine"; NOT_VERIFIED is
        not.
        """
        _write_work_plan(tmp_path, "WP-2026-168")

        result = run_closeout(tmp_path, dry_run=True)

        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")
        # The BLOCKING gate is the one that must be distinguishable: a reader
        # (human or script) must be able to tell "did not run" from "ran and
        # passed". Non-blocking steps may keep plain SKIP.
        assert "| prepush_check | NOT_VERIFIED |" in content
        # dry-run still previews the whole report (that is its job) and still
        # exits 0; what changed is that the report no longer *claims* the
        # blocking gate was satisfied.
        assert result == 0
        assert "**Overall:** PASS" not in content

    def test_stale_work_plan_refusal_is_not_a_mere_warn(self, tmp_path: Path) -> None:
        """WOT-2026-040e (SUBCONJUNTO DECLARADO): un work_plan STALE no es WARN.

        ALCANCE, declarado a proposito: este test cubre SOLO el discriminante
        `STATE.md`/`work_plan.md` -- el eje "bus vacio + commits productivos y 0
        eventos" queda FUERA de este vuelo y sigue fichado. Un subconjunto
        declarado es una decision; uno silencioso es falso_verde.

        El defecto, medido 2026-08-12 en `session_closeout.py:911`: el paso
        `resolve_tickets` marcaba `PASS if ticket_ids else WARN`, y como el exit
        code solo es 1 cuando el overall es FAIL (`:1002-1003`), un cierre que
        RECHAZO un work_plan stale salia con exit 0 igualmente. Es la segunda
        instancia medida (2026-08-06, cierre de WOT-2026-049c): `CLOSE_EXIT=0`
        certificando CERO tickets mientras la sesion entregaba 7 commits.

        Lo que discrimina NO es la lista vacia -- una sesion de mantenimiento
        legitima tambien devuelve `[]` -- sino el RECHAZO: `_resolve_tickets`
        devuelve `stale work_plan.md: ...` cuando se nego a certificar, y
        `no tickets found` cuando simplemente no habia nada. El fix se apoya en
        esa distincion, que ya existia en el `source`.
        """
        _write_work_plan(tmp_path, "WP-2026-168")
        archive = tmp_path / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_text(
            "| WP-2026-168 | completed | ya cerrado | scope | completed | "
            "commit:abc1234 | origen | commit:abc1234 |\n",
            encoding="utf-8",
        )

        tickets, src = _resolve_tickets(tmp_path, None)
        assert tickets == []
        assert "stale work_plan.md" in src

        result = run_closeout(tmp_path, dry_run=True)
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")

        # El rechazo tiene que ser DISTINGUIBLE de "no habia nada que cerrar".
        assert "| resolve_tickets | FAIL |" in content
        assert result == 1

    def test_maintenance_session_without_flight_still_closes(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-040e DoD (d): ANTI-FALSO-POSITIVO, la otra direccion.

        Un cierre legitimo SIN vuelo (mantenimiento: no hay work_plan, no hay
        eventos, no hay nada que certificar) debe SEGUIR pudiendo cerrar. Es la
        mitad que impide que el fix degenere en "toda lista vacia bloquea", que
        convertiria el guard en un tapon para sesiones legitimas.
        """
        tickets, src = _resolve_tickets(tmp_path, None)
        assert tickets == []
        assert "no tickets" in src

        result = run_closeout(tmp_path, dry_run=True)
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")

        assert "| resolve_tickets | WARN |" in content
        assert result == 0

    def test_bus_vacio_commits_without_events_is_fail(self, tmp_path: Path) -> None:
        """WOT-2026-040e (BUS VACIO): productive commits but 0 events -> FAIL.

        WOT-2026-067y: a session with zero bus events closes PASS with
        ``tickets: none``.  To keep testing BUS VACIO, the fixture adds events
        from BEFORE the session window so ``_resolve_tickets`` returns empty
        (they are stale) while the commit AFTER window_start is NOT certified
        by those events.
        """
        import subprocess as _sp
        from unittest.mock import patch

        repo = tmp_path
        repo.mkdir(parents=True, exist_ok=True)
        _sp.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "config", "user.email", "t@e.com"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        _sp.run(
            ["git", "config", "user.name", "T"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / "README.md").write_text("# repo")
        _sp.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", "init"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        # Report establishes window_start 1 hour ago (so it is in the past
        # relative to the commit made immediately after, which uses now).
        _write_report(repo, "2026-05-28 00:00:00 UTC")
        # Old events that fall BEFORE the window → _resolve_tickets returns
        # empty (stale), but the commit is AFTER window_start.
        events = [
            _make_event(
                "STATE_CHANGED",
                "OLD-1",
                "2026-05-01T09:00:00+00:00",
                1,
            ),
        ]
        _write_events_file(repo, events)
        # Productive commit AFTER window
        (repo / "src.py").write_text("x = 1")
        _sp.run(["git", "add", "src.py"], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", "CTL-2026-999: productive work"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        tickets, _src = _resolve_tickets(tmp_path, None)
        assert tickets == []

        # Mock resolve_motor_root to return tmp_path (so git log searches there)
        with patch(
            "runtime.motor_link.resolve_motor_root",
            return_value=tmp_path,
        ):
            result = run_closeout(tmp_path, dry_run=True)
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")

        assert "| resolve_tickets | FAIL |" in content
        assert result == 1

    def test_bus_vacio_execution_log_frozen_adds_second_surface(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-040e AMPLIADO: cuando hay BUS VACIO (commits + 0 eventos),
        el diagnostico mide TAMBIEN execution_log.md y lo anexa al detail.

        WOT-2026-067y: added old events so _resolve_tickets returns empty
        while the commit after window_start remains unverified.
        """
        import subprocess as _sp
        from unittest.mock import patch

        repo = tmp_path / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        _sp.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "config", "user.email", "t@e.com"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        _sp.run(
            ["git", "config", "user.name", "T"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / "README.md").write_text("# repo")
        _sp.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", "init"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / "src.py").write_text("x = 1")
        _sp.run(["git", "add", "src.py"], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", "WOT-2026-999: productive work"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        # execution_log.md congelado: mtime anterior a la ventana. La ventana
        # procede del report previo (REPORT_REL) -- sin el, window_start=None
        # y el guard no puede atribuir congelamiento.
        destino = tmp_path / "destino"
        destino.mkdir(parents=True, exist_ok=True)
        report = destino / ".agent" / "runtime" / "memory" / "session_close_report.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(
            "**Generated:** 2026-08-22T12:00:00+02:00\n", encoding="utf-8"
        )
        # Old events that fall BEFORE the window → stale, so _resolve_tickets
        # returns empty, but the commit AFTER window_start is unverified.
        events = [
            _make_event(
                "STATE_CHANGED",
                "OLD-1",
                "2026-05-01T09:00:00+00:00",
                1,
            ),
        ]
        _write_events_file(destino, events)
        elog = destino / ".agent" / "collaboration" / "execution_log.md"
        elog.parent.mkdir(parents=True, exist_ok=True)
        elog.write_text("# Execution Log -- VUELO 20260730_X\n", encoding="utf-8")
        past = datetime.now().replace(year=2020)
        os.utime(elog, (past.timestamp(), past.timestamp()))

        with patch(
            "runtime.motor_link.resolve_motor_root",
            return_value=repo,
        ):
            result = run_closeout(destino, dry_run=True, skip_slow=True)
        report_path = _generated_report_path(destino, dry_run=True)
        content = report_path.read_text(encoding="utf-8")

        assert "| resolve_tickets | FAIL |" in content
        assert "execution_log.md congelado" in content
        assert result == 1

    def test_bus_vacio_execution_log_fresh_stays_silent(self, tmp_path: Path) -> None:
        """ANTI-FALSO-POSITIVO: un execution_log.md RECIENTE no anade detalle.

        El log congelado solo se reporta cuando de verdad esta congelado; un
        log al dia no debe inflar el diagnostico de un BUS VACIO (y el
        veredicto FAIL por commits+0 eventos se mantiene).

        WOT-2026-067y: added old events + report so _resolve_tickets returns
        empty while the commit after window_start is still unverified.
        """
        import subprocess as _sp
        from unittest.mock import patch

        repo = tmp_path / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        _sp.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "config", "user.email", "t@e.com"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        _sp.run(
            ["git", "config", "user.name", "T"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / "README.md").write_text("# repo")
        _sp.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", "init"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / "src.py").write_text("x = 1")
        _sp.run(["git", "add", "src.py"], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", "WOT-2026-998: fresh work"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        destino = tmp_path / "destino"
        destino.mkdir(parents=True, exist_ok=True)
        report = destino / ".agent" / "runtime" / "memory" / "session_close_report.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(
            "**Generated:** 2026-08-22T12:00:00+02:00\n", encoding="utf-8"
        )
        # Old events that fall BEFORE the window → stale.
        events = [
            _make_event(
                "STATE_CHANGED",
                "OLD-1",
                "2026-05-01T09:00:00+00:00",
                1,
            ),
        ]
        _write_events_file(destino, events)
        elog = destino / ".agent" / "collaboration" / "execution_log.md"
        elog.parent.mkdir(parents=True, exist_ok=True)
        elog.write_text("# Execution Log -- VUELO 20260823_ACTUAL\n", encoding="utf-8")

        with patch(
            "runtime.motor_link.resolve_motor_root",
            return_value=repo,
        ):
            result = run_closeout(destino, dry_run=True, skip_slow=True)
        report_path = _generated_report_path(destino, dry_run=True)
        content = report_path.read_text(encoding="utf-8")

        # Sigue siendo BUS VACIO -> FAIL (el veredicto no cambia solo por el log)
        assert "| resolve_tickets | FAIL |" in content
        assert "execution_log.md congelado" not in content
        assert result == 1

    def test_zero_events_closes_pass_with_tickets_none(self, tmp_path: Path) -> None:
        """WOT-2026-067y: a session without its own bus events closes PASS.

        A planning-only session that produced zero events (and therefore zero
        ``tickets`` in the closeout) must NOT be rejected with Overall FAIL.
        The close declares ``tickets: none`` as a legitimate outcome.
        """
        import subprocess as _sp
        from unittest.mock import patch

        repo = tmp_path
        repo.mkdir(parents=True, exist_ok=True)
        _sp.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "config", "user.email", "t@e.com"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        _sp.run(
            ["git", "config", "user.name", "T"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / "README.md").write_text("# repo")
        _sp.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", "init"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        # No events.jsonl → zero events → PASS.
        # Even with a report establishing a window, zero events means
        # _check_bus_vacio(events_empty=True) returns PASS.
        _write_report(repo, "2026-05-28 00:00:00 UTC")

        tickets, src = _resolve_tickets(tmp_path, None)
        assert tickets == []
        assert "no tickets" in src

        with patch(
            "runtime.motor_link.resolve_motor_root",
            return_value=tmp_path,
        ):
            result = run_closeout(tmp_path, dry_run=True)
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")

        assert "| resolve_tickets | PASS |" in content
        assert result == 0

    def test_unverified_blocking_gate_never_aggregates_to_pass(self) -> None:
        """WOT-2026-040y: an unverified blocking gate can never read as PASS.

        This is the aggregation half of the fix, and the half that made the
        2026-07-25 report dangerous: ``overall_status`` inspects only FAIL and
        WARN, so a step that never ran fell through to ``return "PASS"``.

        WARN, not FAIL, is the correct degradation: nothing failed, we simply do
        not know. Calling it FAIL would trade one false signal for another.

        Scoped deliberately to the aggregation rule rather than to run_closeout:
        cutting the dry-run short would break its legitimate purpose (previewing
        the whole report), which is why the early-cut variant of this fix was
        withdrawn rather than shipped.
        """
        unverified = StepResult(
            name="prepush_check",
            status="NOT_VERIFIED",
            detail="Not run in dry-run mode: this gate was not verified",
            blocking=True,
        )
        report = CloseoutReport(dry_run=True)
        report.steps.append(unverified)

        assert report.overall_status == "WARN"

        # Control: the same status on a NON-blocking step is not a safety signal
        # and must not drag the close down.
        informational = CloseoutReport(dry_run=True)
        informational.steps.append(
            StepResult(
                name="informational",
                status="NOT_VERIFIED",
                detail="not run",
                blocking=False,
            )
        )
        assert informational.overall_status == "PASS"

    def test_prepush_failure_returns_1(self, tmp_path: Path) -> None:
        """When prepush_check fails, returns exit code 1 early."""
        _write_work_plan(tmp_path, "WP-2026-168")

        def _mock_run(script_name, args, project_root, timeout=120):
            if script_name == "prepush_check.py":
                return subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="RUFF FAILED", stderr=""
                )
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout="ok", stderr=""
            )

        with patch("scripts.session_closeout._run_script", side_effect=_mock_run):
            result = run_closeout(tmp_path, dry_run=False)

        assert result == 1
        report_path = _generated_report_path(tmp_path, dry_run=False)
        content = report_path.read_text(encoding="utf-8")
        assert "prepush_check" in content
        assert "FAIL" in content

    def test_prepush_failure_reports_stderr(self, tmp_path: Path) -> None:
        """A stderr-only gate failure remains actionable in the report."""
        _write_work_plan(tmp_path, "WP-2026-168")

        def _mock_run(script_name, args, project_root, timeout=120):
            return subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr="ModuleNotFoundError: No module named 'bus'",
            )

        with patch("scripts.session_closeout._run_script", side_effect=_mock_run):
            result = run_closeout(tmp_path, dry_run=False)

        assert result == 1
        content = _generated_report_path(
            tmp_path,
            dry_run=False,
        ).read_text(encoding="utf-8")
        assert "ModuleNotFoundError" in content

    def test_prepush_failure_announces_report_path_on_console(
        self, tmp_path: Path, capsys
    ) -> None:
        """On prepush FAIL early-exit, the report path is announced to stderr.

        Without it, `--session-close` exits 1 with no console output and the
        operator cannot find where the failure detail was written (the report
        FILE has the detail, but nothing points the caller to it). Mirrors the
        success path's `[closeout] Report (...)` announcement.
        """
        _write_work_plan(tmp_path, "WP-2026-168")

        def _mock_run(script_name, args, project_root, timeout=120):
            if script_name == "prepush_check.py":
                return subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="RUFF FAILED", stderr=""
                )
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout="ok", stderr=""
            )

        with patch("scripts.session_closeout._run_script", side_effect=_mock_run):
            result = run_closeout(tmp_path, dry_run=False)

        assert result == 1
        captured = capsys.readouterr()
        report_path = _generated_report_path(tmp_path, dry_run=False)
        # The console (stderr) must point the caller to the report.
        assert str(report_path) in captured.err
        assert "FAIL" in captured.err

    def test_explicit_ticket_passed_through(self, tmp_path: Path) -> None:
        """Explicit tickets from CLI are used directly."""
        with patch(
            "scripts.session_closeout._run_script", side_effect=self._mock_run_success
        ):
            result = run_closeout(
                tmp_path, dry_run=True, explicit_tickets=["WP-2026-999"]
            )
        assert result == 0
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")
        assert "WP-2026-999" in content

    def test_first_run_fallback_no_report(self, tmp_path: Path) -> None:
        """First-run with no report and no events uses work_plan fallback."""
        _write_work_plan(tmp_path, "WP-2026-168")
        result = run_closeout(tmp_path, dry_run=True)
        assert result == 0
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")
        assert "WP-2026-168" in content
        assert "fallback" in content.lower() or "work_plan" in content.lower()

    def test_manifest_missing_fails(self, tmp_path: Path) -> None:
        """Missing MANIFEST.distribute causes FAIL in report."""
        _write_work_plan(tmp_path, "WP-2026-168")

        with patch(
            "scripts.session_closeout._run_script", side_effect=self._mock_run_success
        ):
            run_closeout(tmp_path, dry_run=True)

        # manifest_check is not blocking in the current impl (WARN/FAIL but non-blocking)
        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")
        assert "manifest_check" in content

    def test_portability_absolute_path_warns(self, tmp_path: Path) -> None:
        """Absolute paths in docs/ trigger WARN in portability check."""
        _write_work_plan(tmp_path, "WP-2026-168")
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "guide.md").write_text(
            f"# Guide\nPath: {Path.home()}/something\n", encoding="utf-8"
        )

        with patch(
            "scripts.session_closeout._run_script", side_effect=self._mock_run_success
        ):
            run_closeout(tmp_path, dry_run=True)

        report_path = _generated_report_path(tmp_path, dry_run=True)
        content = report_path.read_text(encoding="utf-8")
        assert "portability_paths" in content
        assert "WARN" in content

    def test_manifest_resolves_from_motor_link(self, tmp_path: Path) -> None:
        """External-motor topology validates MANIFEST.distribute in repo_motor."""
        motor_root = tmp_path / "motor"
        motor_root.mkdir()
        (motor_root / "MANIFEST.distribute").write_text("", encoding="utf-8")

        project_root = tmp_path / "destination"
        config_dir = project_root / ".agent" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "motor_destination_link.json").write_text(
            json.dumps({"motor_root": str(motor_root)}),
            encoding="utf-8",
        )

        result = _step_manifest_check(project_root)

        assert result.status == "PASS"
        assert "repo_motor" in result.detail


# ---------------------------------------------------------------------------
# Test: step_prepush_check degradation under --skip-gates (WOT-2026-081c)
# ---------------------------------------------------------------------------


class TestStepPrepushCheckDegradation:
    """WOT-2026-081c: a --skip-gates rc==0 must not be reported as a clean pass.

    Mutation proof (verified externally):
      - Mutation A: drop the stdout parse so rc==0 returns PASS literal -> this
        test FAILS (expects WARN, gets PASS).
      - Mutation B: keep the parse but return status=FAIL for the degraded case
        -> this test FAILS (expects WARN, gets FAIL).
    """

    def test_skip_gates_degrades_to_warn_not_skip(self, tmp_path: Path) -> None:
        """A degraded rc==0 becomes WARN (blocking=False) listing the failures."""
        from scripts.closeout_steps.gates import step_prepush_check

        # Real shape printed by prepush_check.py under --skip-gates: every check
        # runs, each blocking failure is printed as a [FAIL] row with its
        # diagnostic indented underneath, and the CLI still exits 0.
        degraded_stdout = "\n".join(
            [
                "=" * 60,
                "PREFLIGHT DE ENTREGA - Reporte",
                "=" * 60,
                "",
                "[OK] Ruff Format Check",
                "",
                "[FAIL] Ruff Check",
                "      scripts/foo.py:12:1: E501 Line too long (95 > 88 characters)",
                "",
                "=" * 60,
                "PREFLIGHT CON FALLOS pero --skip-gates activo: cierre NO bloqueado",
                "  (los fallos de arriba se ignoran por decision explicita del "
                "operador)",
                "=" * 60,
            ]
        )

        def _fake_run_script(script_name, args, project_root, timeout=300):
            assert script_name == "prepush_check.py"
            assert "--skip-gates" in args
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=degraded_stdout, stderr=""
            )

        result = step_prepush_check(
            tmp_path,
            dry_run=False,
            run_script_fn=_fake_run_script,
            process_diagnostic_fn=lambda proc: proc.stderr,
            step_result_cls=StepResult,
            skip_gates=True,
        )

        assert result.status == "WARN", result.detail
        assert result.blocking is False
        assert "Ruff" in result.detail
        assert "E501" in result.detail
        assert "All blocking quality checks passed" not in result.detail


# ---------------------------------------------------------------------------
# Test: CLI argument parsing via main()
# ---------------------------------------------------------------------------


class TestCLI:
    """Tests for CLI argument parsing."""

    def test_dry_run_flag(self, tmp_path: Path) -> None:
        """--dry-run is parsed correctly."""
        _write_work_plan(tmp_path, "WP-2026-168")
        with (
            patch(
                "sys.argv",
                ["session_closeout.py", "--project-root", str(tmp_path), "--dry-run"],
            ),
            patch("scripts.session_closeout.run_closeout") as mock_run,
        ):
            mock_run.return_value = 0
            main()
            mock_run.assert_called_once()
            call_kwargs = mock_run.call_args[1]
            assert call_kwargs["dry_run"] is True

    def test_skip_slow_flag(self, tmp_path: Path) -> None:
        """--skip-slow is parsed correctly."""
        _write_work_plan(tmp_path, "WP-2026-168")
        with (
            patch(
                "sys.argv",
                ["session_closeout.py", "--project-root", str(tmp_path), "--skip-slow"],
            ),
            patch("scripts.session_closeout.run_closeout") as mock_run,
        ):
            mock_run.return_value = 0
            main()
            call_kwargs = mock_run.call_args[1]
            assert call_kwargs["skip_slow"] is True

    def test_ticket_flag(self, tmp_path: Path) -> None:
        """--ticket is parsed into explicit_tickets list."""
        _write_work_plan(tmp_path, "WP-2026-168")
        with (
            patch(
                "sys.argv",
                [
                    "session_closeout.py",
                    "--project-root",
                    str(tmp_path),
                    "--ticket",
                    "WP-2026-999",
                ],
            ),
            patch("scripts.session_closeout.run_closeout") as mock_run,
        ):
            mock_run.return_value = 0
            main()
            call_kwargs = mock_run.call_args[1]
            assert call_kwargs["explicit_tickets"] == ["WP-2026-999"]

    def test_tickets_flag(self, tmp_path: Path) -> None:
        """--tickets is parsed into explicit_tickets list."""
        _write_work_plan(tmp_path, "WP-2026-168")
        with (
            patch(
                "sys.argv",
                [
                    "session_closeout.py",
                    "--project-root",
                    str(tmp_path),
                    "--tickets",
                    "WP-2026-001,WP-2026-002",
                ],
            ),
            patch("scripts.session_closeout.run_closeout") as mock_run,
        ):
            mock_run.return_value = 0
            main()
            call_kwargs = mock_run.call_args[1]
            assert call_kwargs["explicit_tickets"] == ["WP-2026-001", "WP-2026-002"]

    def test_nonexistent_project_root_exits_1(self, tmp_path: Path) -> None:
        """Non-existent project root returns exit code 1."""
        bad_path = tmp_path / "nonexistent"
        with patch(
            "sys.argv",
            ["session_closeout.py", "--project-root", str(bad_path)],
        ):
            result = main()
            assert result == 1


class TestCheckVersionedFilenames:
    """Tests for _check_versioned_filenames — ticket-ID-in-filename barrier."""

    @staticmethod
    def _mock_git_ls_files(
        files: list[str], returncode: int = 0, stderr: str = ""
    ) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=["git", "ls-files"],
            returncode=returncode,
            stdout="\n".join(files),
            stderr=stderr,
        )

    def test_clean_repo_returns_pass(self, tmp_path: Path) -> None:
        """No ticket IDs in any versioned filename → PASS."""
        mock = self._mock_git_ls_files(
            ["README.md", "scripts/session_closeout.py", "tests/test_utils.py"]
        )
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "PASS"

    def test_detects_wt_ticket_in_filename(self, tmp_path: Path) -> None:
        """WT-YYYY-NNN in basename → FAIL."""
        mock = self._mock_git_ls_files(
            ["README.md", "docs/BUS_ARCHITECTURE_WT-2026-210.md"]
        )
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "FAIL"
        assert "BUS_ARCHITECTURE_WT-2026-210.md" in result.detail

    def test_detects_underscore_test_pattern(self, tmp_path: Path) -> None:
        """test_wt_YYYY_NNNa.py underscore pattern → FAIL."""
        mock = self._mock_git_ls_files(["tests/test_wt_2026_252a.py"])
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "FAIL"
        assert "test_wt_2026_252a.py" in result.detail

    def test_detects_plan_prefix(self, tmp_path: Path) -> None:
        """PLAN-YYYY-NNN in basename → FAIL."""
        mock = self._mock_git_ls_files(["PLAN-2026-252.md"])
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "FAIL"
        assert "PLAN-2026-252" in result.detail

    def test_detects_wp_prefix(self, tmp_path: Path) -> None:
        """WP-YYYY-NNN in basename → FAIL."""
        mock = self._mock_git_ls_files(["docs/WP-2026-100-plan.md"])
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "FAIL"
        assert "WP-2026-100" in result.detail

    def test_ignores_content_with_ticket_ids(self, tmp_path: Path) -> None:
        """Ticket IDs in file content, not filename → PASS."""
        mock = self._mock_git_ls_files(["utils.py"])
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "PASS"

    def test_paths_are_motor_relative(self, tmp_path: Path) -> None:
        """Diagnostic uses motor-relative paths, never absolute paths."""
        mock = self._mock_git_ls_files(["docs/BUS_ARCHITECTURE_WT-2026-210.md"])
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert "docs/BUS_ARCHITECTURE_WT-2026-210.md" in result.detail
        assert str(tmp_path) not in result.detail

    def test_git_failure_returns_warn(self, tmp_path: Path) -> None:
        """Git command timeout → WARN, not crash."""
        with patch(
            "scripts.session_closeout.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["git", "ls-files"], timeout=30),
        ):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "WARN"

    def test_git_nonzero_exit_returns_warn(self, tmp_path: Path) -> None:
        """Git ls-files non-zero exit → WARN."""
        mock = self._mock_git_ls_files(
            [], returncode=128, stderr="fatal: not a git repo"
        )
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "WARN"

    def test_detects_suffixed_wt_ticket(self, tmp_path: Path) -> None:
        """WT-YYYY-NNNa with suffixed letter → FAIL."""
        mock = self._mock_git_ls_files(["docs/PLAN_WT-2026-233c.md"])
        with patch("scripts.session_closeout.subprocess.run", return_value=mock):
            result = _check_versioned_filenames(tmp_path)
        assert result.status == "FAIL"
        assert "PLAN_WT-2026-233c.md" in result.detail


# ---------------------------------------------------------------------------
# WOT-2026-011a: closeout fails closed on an uncommitted archival rename.
# Regression must reproduce the REAL closeout mutation (run the archiver), not
# an empty mock: the archiver moves a closed AUDIT_/STRATEGY_ artifact into
# _archive/plan_audit/ without committing, and step_archive_collaboration must
# turn that delete+untracked limbo into a blocking FAIL.
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_destino_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    (repo / "README.md").write_text("# repo", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


def _seed_collab_with_closed_artifact(repo: Path) -> None:
    """Active ticket A in work_plan.md + a committed AUDIT_ for closed ticket B.
    The archiver moves B (non-active) into _archive/plan_audit/ without committing.
    """
    collab = repo / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "work_plan.md").write_text(
        "# work_plan.md -- WOT-2026-011a" + chr(10), encoding="utf-8"
    )
    (collab / "AUDIT_WOT-2026-999z.md").write_text("closed audit", encoding="utf-8")
    _git(repo, "add", "--", ".agent/collaboration/work_plan.md")
    _git(repo, "add", "--", ".agent/collaboration/AUDIT_WOT-2026-999z.md")
    _git(repo, "commit", "-m", "seed collaboration")


class TestArchiveRenameFailsClosed011a:
    """The barrier lives at the mutation point and reuses the canonical helper.

    The test runs the REAL archiver against a real git repo via a run_script_fn
    that points at the motor script (production resolves it the same way through
    runtime.motor_link). The archiver performs the genuine shutil.move, so the
    delete+untracked limbo is real, not mocked.
    """

    @staticmethod
    def _real_archiver_runner():
        import sys

        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"

        def run_script_fn(script_name, args, project_root, timeout=60):
            script_path = scripts_dir / script_name
            return subprocess.run(
                [sys.executable, str(script_path), *args],
                cwd=str(project_root),
                capture_output=True,
                text=True,
                timeout=timeout,
            )

        return run_script_fn

    def _run_step(self, repo: Path) -> StepResult:
        return _step_archive_collaboration_impl(
            repo,
            False,
            run_script_fn=self._real_archiver_runner(),
            step_result_cls=StepResult,
        )

    def test_real_archiver_stages_rename_and_step_passes(self, tmp_path: Path) -> None:
        """WOT-2026-013h: the REAL archiver now stages the rename, so the closeout
        step PASSES with no inherited limbo -- and crucially without committing.

        Before 013h this same path returned FAIL (the archiver left ``D old +
        ?? new`` and the 011a barrier blocked, forcing a manual reconcile that the
        NEXT ticket inherited). After 013h the archiver stages both sides, the
        canonical detector passes, and the step returns PASS. The 011a fail-closed
        barrier itself stays intact -- it is still exercised by the partial-move /
        timeout tests below, which create the limbo without staging.
        """
        repo = tmp_path / "destino"
        _init_destino_repo(repo)
        _seed_collab_with_closed_artifact(repo)

        def _head() -> str:
            return subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        head_before = _head()

        result = self._run_step(repo)

        # The archiver actually moved the closed artifact (real mutation).
        moved = repo / ".agent/collaboration/_archive/plan_audit/AUDIT_WOT-2026-999z.md"
        assert moved.exists(), "archiver must have moved the closed artifact"
        assert not (repo / ".agent/collaboration/AUDIT_WOT-2026-999z.md").exists()

        # The step PASSES: the archiver staged the rename, so there is no limbo.
        assert result.status == "PASS", result.detail
        assert "archive_rename_uncommitted" not in result.detail

        # No opaque auto-commit: HEAD is unchanged. The staged rename rides the
        # closeout's own documentation commit.
        head_after = _head()
        assert head_after == head_before, "archiver must not create a commit"

        # The rename is in the index (staged), not in the D+?? limbo.
        out = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        # No untracked archived copy and no unstaged delete remain.
        assert "?? .agent/collaboration/_archive/plan_audit/" not in out
        assert " D .agent/collaboration/AUDIT_WOT-2026-999z.md" not in out

    @staticmethod
    def _partial_move_runner(returncode=None, timeout=False):
        """run_script_fn that performs the archiver's real shutil.move on the
        closed artifact (the limbo-creating mutation) and THEN signals failure:
        either a non-zero returncode or a TimeoutExpired. Models a partial
        archive that did not exit cleanly."""
        import shutil
        from types import SimpleNamespace

        def run_script_fn(script_name, args, project_root, timeout_arg=60, **kw):
            collab = Path(project_root) / ".agent" / "collaboration"
            src = collab / "AUDIT_WOT-2026-999z.md"
            if src.exists():
                dest = collab / "_archive" / "plan_audit" / src.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest))
            if timeout:
                raise subprocess.TimeoutExpired(cmd="archiver", timeout=60)
            return SimpleNamespace(returncode=returncode, stdout="", stderr="boom")

        return run_script_fn

    def _run_step_with(self, repo: Path, runner) -> StepResult:
        return _step_archive_collaboration_impl(
            repo,
            False,
            run_script_fn=runner,
            step_result_cls=StepResult,
        )

    def test_partial_move_then_nonzero_exit_fails_closed(self, tmp_path: Path) -> None:
        # Fail-open hole guard: a partial move + non-zero exit must NOT degrade to
        # WARN (which session_closeout maps to exit 0). The limbo gates fail-closed
        # regardless of the archiver exit code.
        repo = tmp_path / "destino"
        _init_destino_repo(repo)
        _seed_collab_with_closed_artifact(repo)

        result = self._run_step_with(repo, self._partial_move_runner(returncode=2))

        assert result.status == "FAIL", result.detail
        assert "archive_rename_uncommitted" in result.detail

    def test_partial_move_then_timeout_fails_closed(self, tmp_path: Path) -> None:
        # Same hole via TimeoutExpired: a half-done move before a timeout is still
        # a blocking limbo, not a benign WARN.
        repo = tmp_path / "destino"
        _init_destino_repo(repo)
        _seed_collab_with_closed_artifact(repo)

        result = self._run_step_with(repo, self._partial_move_runner(timeout=True))

        assert result.status == "FAIL", result.detail
        assert "archive_rename_uncommitted" in result.detail

    def test_nonzero_exit_without_limbo_stays_warn(self, tmp_path: Path) -> None:
        # No false positive: a non-zero exit that did NOT leave a rename limbo
        # keeps the prior WARN behavior (no over-blocking).
        repo = tmp_path / "destino"
        _init_destino_repo(repo)
        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# work_plan.md -- WOT-2026-011a" + chr(10), encoding="utf-8"
        )
        _git(repo, "add", "--", ".agent/collaboration/work_plan.md")
        _git(repo, "commit", "-m", "seed")

        from types import SimpleNamespace

        def runner(script_name, args, project_root, timeout_arg=60, **kw):
            return SimpleNamespace(returncode=3, stdout="", stderr="x")

        result = self._run_step_with(repo, runner)

        assert result.status == "WARN", result.detail
        assert "archive_rename_uncommitted" not in result.detail

    def test_clean_archive_still_passes(self, tmp_path: Path) -> None:
        # No closed artifact to move: the archiver is a no-op and the tree stays
        # clean, so the step keeps returning PASS (no false positive).
        repo = tmp_path / "destino"
        _init_destino_repo(repo)
        collab = repo / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# work_plan.md -- WOT-2026-011a" + chr(10), encoding="utf-8"
        )
        _git(repo, "add", "--", ".agent/collaboration/work_plan.md")
        _git(repo, "commit", "-m", "seed clean collaboration")

        result = self._run_step(repo)

        assert result.status == "PASS", result.detail
        assert "archive_rename_uncommitted" not in result.detail


# ---------------------------------------------------------------------------
# WOT-2026-058j: the closeout emits SESSION_CLOSE_RECORDED so the next
# session's detection window is not silently empty.
# ---------------------------------------------------------------------------


def _write_archived_backlog(repo: Path, ticket_id: str) -> None:
    """Seed `_archive/backlog_done.md` with `ticket_id` as closed."""
    archive = repo / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text(
        "# Backlog -- historico\n\n"
        "| Ticket | Estado | Nota |\n"
        "|--------|--------|------|\n"
        f"| {ticket_id} | completed | cerrado en sesion anterior |\n",
        encoding="utf-8",
    )


def _commit_ticket_work(repo: Path, ticket_id: str) -> None:
    """Commit a real productive change naming `ticket_id` in the subject."""
    (repo / "feature.py").write_text("x = 1", encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    _git(repo, "commit", "-m", f"{ticket_id}: deliver the close signal")


def _success_runner(*args, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout="ok", stderr="")


class TestSessionCloseRecorded058j:
    """WOT-2026-058j DoD: closeout leaves a bus trace for commit-delivered
    sessions, and the trace flips the stale-work_plan refusal into detection."""

    def test_control_negative_stale_refusal(self, tmp_path: Path) -> None:
        """(b) CONTROL NEGATIVO: without a seeded event and with work_plan.md
        pointing at an archived ticket, ticket_src carries
        STALE_WORK_PLAN_MARKER. This is the FAIL of today."""
        _write_work_plan(tmp_path, "WOT-2026-026k")
        _write_archived_backlog(tmp_path, "WOT-2026-026k")

        tickets, src = _resolve_tickets(tmp_path, None)

        assert tickets == []
        assert STALE_WORK_PLAN_MARKER in src

    def test_seeded_event_flips_refusal_to_detection(self, tmp_path: Path) -> None:
        """(a1) EVENTO SEMBRADO: an event written with EventBus.emit INSIDE the
        window returned by _resolve_session_window is detected by
        _detect_tickets_in_window and makes _resolve_tickets report "detected
        in session window" with no stale marker -- the exact event the fix now
        emits at close."""
        _write_work_plan(tmp_path, "WOT-2026-026k")
        _write_archived_backlog(tmp_path, "WOT-2026-026k")
        _write_report(tmp_path, "2026-05-27 00:00:00 UTC")

        events_dir = tmp_path / ".agent" / "runtime" / "events"
        bus = EventBus(events_dir)
        bus.emit(
            event_type=SESSION_CLOSE_RECORDED,
            ticket_id="WOT-2026-058j",
            actor="SUPERVISOR",
            payload={
                "ticket_id": "WOT-2026-058j",
                "source": "direct_commit",
                "closeout_status": "PASS",
            },
            timestamp="2026-05-28T09:00:00+00:00",
        )

        window_start, _src = _resolve_session_window(tmp_path)
        assert window_start is not None
        events = _read_events(tmp_path)
        detected = _detect_tickets_in_window(events, window_start)
        assert "WOT-2026-058j" in detected

        tickets, src = _resolve_tickets(tmp_path, None)
        assert tickets == ["WOT-2026-058j"]
        assert "detected in session window" in src
        assert STALE_WORK_PLAN_MARKER not in src

    def test_extraction_from_real_commits(self, tmp_path: Path) -> None:
        """(a2) EXTRACCION DESDE COMMITS REALES: a real git repo (init_git_repo
        pattern, real git subprocess) whose commit subject names a ticket
        yields exactly that id from _has_productive_commits -- the id the
        productive emission must carry. Without this, (a1) only proves a
        synthetic id."""
        repo = tmp_path / "repo"
        _init_destino_repo(repo)
        _commit_ticket_work(repo, "WOT-2026-058j")

        found, ids = _has_productive_commits(repo, repo, None)

        assert found is True
        assert ids == ["WOT-2026-058j"]

    def test_commits_without_ticket_subjects_harvest_empty(
        self, tmp_path: Path
    ) -> None:
        """(e) RETORNO VACIO SIN SUBJECTS: commits exist but none name a ticket
        -> found=True with an empty id list (nothing to emit)."""
        repo = tmp_path / "repo"
        _init_destino_repo(repo)
        (repo / "chore.txt").write_text("x", encoding="utf-8")
        _git(repo, "add", "--", "chore.txt")
        _git(repo, "commit", "-m", "chore: no ticket in subject")

        found, ids = _has_productive_commits(repo, repo, None)

        assert found is True
        assert ids == []

    def test_event_does_not_alter_state_machine(self) -> None:
        """(c) NO ALTERA LA MAQUINA DE ESTADOS: SESSION_CLOSE_RECORDED maps to
        no target state, so the reentry guard returns None and the event can
        never reopen a ticket."""
        target = EventBus._reentry_target_state(
            "SESSION_CLOSE_RECORDED", {"ticket_id": "WOT-2026-058j"}
        )
        assert target is None

    def test_closeout_emits_signal_in_real_flow(self, tmp_path: Path) -> None:
        """(d) FLUJO REAL: run_closeout (non-dry) with real git repos writes a
        SESSION_CLOSE_RECORDED event into events.jsonl for the ticket named in
        the window's commits. MUTATION: revert the productive emission (the
        `if overall_status != "FAIL" and not dry_run:` block in run_closeout)
        and this test fails -- the event is absent from events.jsonl."""
        import runtime.motor_link

        destino = tmp_path / "destino"
        motor = tmp_path / "motor"
        _init_destino_repo(destino)
        _init_destino_repo(motor)
        _commit_ticket_work(destino, "WOT-2026-058j")
        # A previous close report anchors the window BEFORE the commit.
        _write_report(destino, "2026-05-27 00:00:00 UTC")
        _write_work_plan(destino, "WOT-2026-058j")
        # WOT-2026-066i: el escritor de targets resuelve la raiz por el
        # `delivery_authority` DECLARADO del contrato del ticket (D2: la
        # ausencia es fail-closed). Los commits de este fixture viven en el
        # destino, asi que el contrato declara repo_destino y el link declara
        # el prefijo WOT para que `resolve_prefix` localice esa raiz.
        _link = destino / ".agent" / "config" / "motor_destination_link.json"
        _link.parent.mkdir(parents=True, exist_ok=True)
        _link.write_text(
            json.dumps(
                {
                    "motor_root": str(motor),
                    "ticket_prefix": "WOT",
                    "destination_root": str(destino),
                }
            ),
            encoding="utf-8",
        )
        _plan = destino / ".agent" / "collaboration" / "work_plan.md"
        _plan.write_text(
            "# Work Plan\n\n## Metadata\n- **ID:** WOT-2026-058j\n"
            "- **Estado:** APPROVED\n- **delivery_authority:** repo_destino\n",
            encoding="utf-8",
        )

        with (
            patch("scripts.session_closeout._run_script", side_effect=_success_runner),
            patch.object(runtime.motor_link, "resolve_motor_root", return_value=motor),
        ):
            result = run_closeout(destino, dry_run=False, skip_slow=True)

        assert result == 0
        events_path = destino / ".agent" / "runtime" / "events" / "events.jsonl"
        assert events_path.exists(), "the close flow must have written events.jsonl"
        events = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        signals = [
            ev
            for ev in events
            if ev.get("event_type") == SESSION_CLOSE_RECORDED
            and ev.get("ticket_id") == "WOT-2026-058j"
        ]
        assert signals, "no SESSION_CLOSE_RECORDED event in the real close flow"
        assert signals[0]["actor"] == "SUPERVISOR"
        assert signals[0]["payload"]["ticket_id"] == "WOT-2026-058j"
        assert signals[0]["payload"]["source"] == "direct_commit"
        assert signals[0]["payload"]["closeout_status"] in ("PASS", "WARN")

    def test_dry_run_does_not_emit(self, tmp_path: Path) -> None:
        """(e) HERMETICIDAD: dry-run never mutates the bus -- no signal event
        is written, and the run exits 0 without side effects."""
        import runtime.motor_link

        destino = tmp_path / "destino"
        motor = tmp_path / "motor"
        _init_destino_repo(destino)
        _init_destino_repo(motor)
        _commit_ticket_work(destino, "WOT-2026-058j")
        _write_report(destino, "2026-05-27 00:00:00 UTC")
        _write_work_plan(destino, "WOT-2026-058j")

        with (
            patch("scripts.session_closeout._run_script", side_effect=_success_runner),
            patch.object(runtime.motor_link, "resolve_motor_root", return_value=motor),
        ):
            result = run_closeout(destino, dry_run=True, skip_slow=True)

        assert result == 0
        events_path = destino / ".agent" / "runtime" / "events" / "events.jsonl"
        if events_path.exists():
            assert SESSION_CLOSE_RECORDED not in events_path.read_text(
                encoding="utf-8"
            ), "dry-run must not write close signals"

    def test_bus_vacio_consumer_survives_harvest_signature(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """(e) HERMETICIDAD: the :300 consumer keeps working after the
        _has_productive_commits signature change, driven ONLY by mocked git
        (no real tree)."""
        import runtime.motor_link

        monkeypatch.setattr(
            runtime.motor_link, "resolve_motor_root", lambda project_root: tmp_path
        )
        with_commit = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="abc1234 WOT-2026-058j: work\n",
            stderr="",
        )
        monkeypatch.setattr(
            "scripts.session_closeout.subprocess.run", lambda *a, **k: with_commit
        )
        # events_empty=False preserves BUS VACIO behaviour when tested
        # directly (the new default would short-circuit with PASS).
        assert _check_bus_vacio(tmp_path, None, events_empty=False) == "FAIL"
        found, ids = _has_productive_commits(tmp_path, tmp_path, None)
        assert found is True
        assert ids == ["WOT-2026-058j"]

        empty = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        monkeypatch.setattr(
            "scripts.session_closeout.subprocess.run", lambda *a, **k: empty
        )
        assert _check_bus_vacio(tmp_path, None, events_empty=False) == "WARN"
        found, ids = _has_productive_commits(tmp_path, tmp_path, None)
        assert found is False
        assert ids == []

    def test_no_ticket_ids_harvested_emits_nothing(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """(e) HERMETICIDAD: with zero ticket IDs harvested, nothing is written
        and the step reports PASS with an explicit detail."""
        import runtime.motor_link

        monkeypatch.setattr(
            runtime.motor_link, "resolve_motor_root", lambda project_root: tmp_path
        )
        empty = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        monkeypatch.setattr(
            "scripts.session_closeout.subprocess.run", lambda *a, **k: empty
        )

        result = _emit_session_close_recorded(
            tmp_path, datetime(2026, 5, 27, tzinfo=timezone.utc), "WARN"
        )

        assert result.status == "PASS"
        assert "no ticket IDs harvested" in result.detail
        events_path = tmp_path / ".agent" / "runtime" / "events" / "events.jsonl"
        assert not events_path.exists()

    def test_no_window_skips_emission(self, tmp_path: Path) -> None:
        """(e) HERMETICIDAD: without a session window there is nothing to
        describe, so emission is SKIP and nothing is written."""
        result = _emit_session_close_recorded(tmp_path, None, "PASS")
        assert result.status == "SKIP"

    def test_bus_failure_is_non_blocking_warn(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """(5.4) Si el bus lanza, el cierre NO cae: WARN no-bloqueante y el
        close continua -- emision es observabilidad, no un gate."""
        import runtime.motor_link

        monkeypatch.setattr(
            runtime.motor_link, "resolve_motor_root", lambda project_root: tmp_path
        )
        with_commit = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="abc1234 WOT-2026-058j: work\n",
            stderr="",
        )
        monkeypatch.setattr(
            "scripts.session_closeout.subprocess.run", lambda *a, **k: with_commit
        )

        def _boom(*args, **kwargs):
            raise RuntimeError("bus on fire")

        monkeypatch.setattr("bus.event_bus.EventBus.emit", _boom)

        result = _emit_session_close_recorded(
            tmp_path, datetime(2026, 5, 27, tzinfo=timezone.utc), "PASS"
        )

        assert result.status == "WARN"
        assert result.blocking is False


# ---------------------------------------------------------------------------
# WOT-2026-061c: certification by landed archived commit (commits -> archive)
# ---------------------------------------------------------------------------


_CERT_TEST_ID = "WOT-2026-456t"


def _rnd_sha() -> str:
    import secrets

    return secrets.token_hex(20)


def _cert_init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    # The clone's "origin" IS this checked-out repo: allow pushing into it
    # anyway (the pushed branch's worktree is stale in the fixture, refs are
    # all any consumer here reads).
    _git(repo, "config", "receive.denyCurrentBranch", "ignore")
    (repo / "README.md").write_text("# repo", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


def _cert_origin_clone(src: Path) -> tuple[Path, Path]:
    """Clone src (pushes its current history as the origin's baseline)."""
    clone = src.parent / f"{src.name}-clone"
    _git(Path(str(src.parent)), "clone", str(src).replace("\\", "/"), str(clone))
    _git(clone, "config", "user.email", "t@e.com")
    _git(clone, "config", "user.name", "T")
    _git(clone, "push", "-u", "origin", "main")
    return clone, clone / "origin.git"


def _cert_commit_in(repo: Path, ticket_id: str) -> str:
    (repo / f"f_{ticket_id}.py").write_text("x = 1", encoding="utf-8")
    _git(repo, "add", f"f_{ticket_id}.py")
    _git(repo, "commit", "-m", f"{ticket_id}: productive delivery")
    return _git_stdout(repo, "rev-parse", "HEAD")


def _git_stdout(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


class TestResolveTicketsCertification061c:
    """WOT-2026-061c: a direct-commit session (empty bus) certifies the tickets
    whose WINDOW commits are backed by archived landed rows.

    DIRECTION OF INFERENCE is the property under test: candidates come ONLY from
    `_has_productive_commits` (this session's window), and the archive is queried
    about those candidates -- never the other way around. Seeded fixtures live
    under tmp_path with short names (Windows MAX_PATH).
    """

    def _fixture(
        self, tmp_path: Path, *, with_product: bool = True, push_product: bool = True
    ) -> dict:
        """Dest + motor with pushed origin baselines; optional in-window delivery.

        push_product=False leaves the delivery commit local-only, which is what
        the rejection tests need: otherwise CAPA 3 of the landed guard certifies
        by SUBJECT convention (the ticket-ID is in an origin/main subject) and a
        broken citation could not be observed at all.
        """
        home = tmp_path / "h"
        dest = home / "d"
        motor = home / "m"
        _cert_init_repo(dest)
        _cert_init_repo(motor)
        dest, _dest_remote = _cert_origin_clone(dest)
        motor, _motor_remote = _cert_origin_clone(motor)
        sha = ""
        if with_product:
            sha = _cert_commit_in(motor, _CERT_TEST_ID)
            if push_product:
                _git(motor, "push", "origin", "main")
        _write_report(dest, "2020-01-01 00:00:00 UTC")
        return {"dest": dest, "motor": motor, "sha": sha}

    def _archive_row(self, dest: Path, ticket_id: str, sha: str) -> None:
        archive = dest / ".agent" / "collaboration" / "_archive"
        archive.mkdir(parents=True, exist_ok=True)
        (archive / "backlog_done.md").write_text(
            "# Backlog -- historico\n\n"
            "| Ticket | Estado | Nota | Evidencia |\n"
            "|--------|--------|------|-----------|\n"
            f"| {ticket_id} | completed | cierra por landed commit | commit:{sha} |\n",
            encoding="utf-8",
        )

    def test_resolve_tickets_certifies_by_archived_sha(self, tmp_path: Path) -> None:
        """Window commit + archived row citing its landed sha -> certifies WITHOUT
        any bus event. This is the H-C1 unblock: len(ids) == 1."""
        fx = self._fixture(tmp_path)
        self._archive_row(fx["dest"], _CERT_TEST_ID, fx["sha"][:7])
        import runtime.motor_link

        with patch.object(
            runtime.motor_link, "resolve_motor_root", return_value=fx["motor"]
        ):
            tickets, src = _resolve_tickets(fx["dest"], None)
        assert len(tickets) == 1
        assert tickets == [_CERT_TEST_ID]
        assert "certified by archived landed commit" in src

    def test_resolve_tickets_rejects_sha_not_ancestor(self, tmp_path: Path) -> None:
        """An archived sha that exists as a git object but lands by NO layer
        (orphaned by a branch delete: not an ancestor of origin/main, not
        reachable from HEAD) does not certify: ids == []. Discriminates
        "certifies for real" from "accepts any citation". The product commit
        is NOT pushed, otherwise CAPA 3 (subject convention) would certify it
        legitimately and the broken citation could not be observed."""
        fx = self._fixture(tmp_path, push_product=False)
        motor = fx["motor"]
        orphan = fx["sha"]
        # orphan the delivery: main goes back to the pushed baseline, the
        # product commit survives only as an unreachable object.
        _git(motor, "reset", "--hard", "origin/main")
        self._archive_row(fx["dest"], _CERT_TEST_ID, orphan)
        import runtime.motor_link

        with patch.object(runtime.motor_link, "resolve_motor_root", return_value=motor):
            tickets, _src = _resolve_tickets(fx["dest"], None)
        assert tickets == []

    def test_resolve_tickets_rejects_sha_without_git_object(
        self, tmp_path: Path
    ) -> None:
        """An invented sha (WARN: no git object anywhere) does not certify: ids
        == []. The delivery is committed but STAYS OUT OF origin/main, so CAPA 3
        (subject convention) cannot bless the broken citation either."""
        fx = self._fixture(tmp_path, with_product=False)
        self._archive_row(fx["dest"], _CERT_TEST_ID, _rnd_sha())
        import runtime.motor_link

        with patch.object(
            runtime.motor_link, "resolve_motor_root", return_value=fx["motor"]
        ):
            tickets, _src = _resolve_tickets(fx["dest"], None)
        assert tickets == []

    def test_resolve_tickets_rejects_archived_sha_from_other_session(
        self, tmp_path: Path
    ) -> None:
        """CRITICO-1 (unanime): the forbidden direction. A row whose sha IS landed
        and archived, but whose commit is NOT in this session's window harvest,
        must not certify -- otherwise an empty-bus session certifies whatever the
        archive happens to hold last."""
        fx = self._fixture(tmp_path, with_product=False)
        seed = _git_stdout(fx["motor"], "rev-parse", "origin/main")
        self._archive_row(fx["dest"], "WOT-2026-458z", seed)
        dest = fx["dest"]
        from scripts.session_closeout import _harvest_window_commits_by_root

        ws = _resolve_session_window(dest)[0]
        _pr, _oo, harvest = _harvest_window_commits_by_root(dest, fx["motor"], ws)
        assert "WOT-2026-458z" not in harvest, (
            "fixture invalido: el seed CAE en la ventana y el test mediria otra cosa"
        )
        import runtime.motor_link

        with patch.object(
            runtime.motor_link, "resolve_motor_root", return_value=fx["motor"]
        ):
            tickets, _src = _resolve_tickets(dest, None)
        assert tickets == []

    def test_resolve_tickets_commits_without_archive_stays_fail(
        self, tmp_path: Path
    ) -> None:
        """ALTO-3: window commits with NO archived row -> empty resolution and
        the BUS VACIO verdict stays FAIL: the new path never opens a spurious
        PASS branch."""
        fx = self._fixture(tmp_path)
        import runtime.motor_link

        with patch.object(
            runtime.motor_link, "resolve_motor_root", return_value=fx["motor"]
        ):
            tickets, src = _resolve_tickets(fx["dest"], None)
            assert tickets == []
            assert "no tickets" in src
            assert (
                _check_bus_vacio(
                    fx["dest"],
                    _resolve_session_window(fx["dest"])[0],
                    events_empty=False,
                )
                == "FAIL"
            )

    def test_certification_path_harvests_window_never_sweeps_archive(self) -> None:
        """DoD "fuente del sha auditada": the new branch must take its candidates
        from `_has_productive_commits` and REUSE the landed-guard module (import,
        not reimplementation). A silent sweep of the archive would keep every
        functional test green -- this pins the direction statically."""
        import inspect

        import scripts.session_closeout as sc

        src = inspect.getsource(sc._resolve_tickets)
        assert "_has_productive_commits" in src, (
            "la certificacion no puede partir del harvest de la ventana"
        )
        # La via nueva no reimplementa el escaneo: lo COMPARTE con el gate
        # BUS-VACIO a traves del helper por-repo. Dos scans distintos del mismo
        # hecho es como un harvest y un gate driftean.
        body = inspect.getsource(sc._productive_commits_and_ids)
        assert "git" in body and "--since" in body
        assert "_productive_commits_and_ids" in inspect.getsource(
            sc._has_productive_commits
        ), "_has_productive_commits debe delegar en _productive_commits_and_ids"
        whole = inspect.getsource(sc)
        assert "scripts.check_backlog_commits_landed" in whole and (
            "parse_archived_commits" in whole
        ), (
            "parse_archived_commits/audit se IMPORTAN (patron agent_controller), "
            "no se reimplementan"
        )


# ---------------------------------------------------------------------------
# Test: WOT-2026-070v — archive_event_bus runs AFTER session_close_recorded
# ---------------------------------------------------------------------------


class TestWOT2026070vArchiveOrder:
    """Tests for WOT-2026-070v: archive_event_bus must run AFTER
    _emit_session_close_recorded so that SESSION_CLOSE_RECORDED lands in the
    active bus before it is archived.

    DoD (b): test that reproduces the real scenario — step order must show
    archive_event_bus AFTER session_close_recorded.  Must FAIL with the old
    order and PASS with the fix.

    DoD (d1): dry_run=True must still invoke _step_archive_event_bus (with
    dry_run=True propagated, which decides internally not to mutate disk).

    NOTE: Both steps are appended to report.steps AFTER _generate_report is
    called, so they won't appear in the report FILE.  We mock _generate_report
    to capture the report object and check report.steps directly.
    """

    @staticmethod
    def _mock_run_success(*args, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=[], returncode=0, stdout="ok", stderr=""
        )

    def test_archive_event_bus_after_session_close_recorded(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-070v DoD (b): archive_event_bus step must appear AFTER
        session_close_recorded in report.steps.

        The fix moves `_step_archive_event_bus` from before `_generate_report`
        to after `_emit_session_close_recorded`.  This test verifies that order
        by inspecting report.steps directly (both steps are appended AFTER
        _generate_report, so they won't appear in the report FILE).

        Uses dry_run=False so _emit_session_close_recorded is actually called
        (it is skipped when dry_run=True due to the `not dry_run` condition).
        """
        _write_work_plan(tmp_path, "WOT-2026-070v")

        captured_report: list[CloseoutReport] = []

        def _capture_report(report: CloseoutReport, project_root: Path) -> Path:
            captured_report.append(report)
            return _generated_report_path(project_root, dry_run=True)

        with (
            patch(
                "scripts.session_closeout._generate_report",
                side_effect=_capture_report,
            ),
            patch(
                "scripts.session_closeout._run_script",
                side_effect=self._mock_run_success,
            ),
        ):
            run_closeout(tmp_path, dry_run=False)

        assert len(captured_report) == 1
        steps = captured_report[0].steps
        step_names = [s.name for s in steps]

        archive_idx = None
        emit_idx = None
        for i, name in enumerate(step_names):
            if "archive_event_bus" in name.lower():
                archive_idx = i
            if "session_close_recorded" in name.lower():
                emit_idx = i

        assert archive_idx is not None, (
            f"archive_event_bus step must be in report.steps; steps: {step_names}"
        )
        assert emit_idx is not None, (
            f"session_close_recorded step must be in report.steps; steps: {step_names}"
        )
        assert archive_idx > emit_idx, (
            f"archive_event_bus (pos {archive_idx}) must come AFTER "
            f"session_close_recorded (pos {emit_idx}); "
            f"order: {step_names}"
        )

    def test_dry_run_still_invokes_archive_event_bus(self, tmp_path: Path) -> None:
        """WOT-2026-070v DoD (d1): _step_archive_event_bus must still be
        invoked in dry_run=True mode (with dry_run=True propagated), even
        after the reordering.

        The old order had archive_event_bus unconditionally before the emit
        block.  The new order places it unconditionally AFTER the emit block.
        In both cases it must appear in report.steps.
        """
        _write_work_plan(tmp_path, "WOT-2026-070v")

        captured_report: list[CloseoutReport] = []

        def _capture_report(report: CloseoutReport, project_root: Path) -> Path:
            captured_report.append(report)
            return _generated_report_path(project_root, dry_run=True)

        with (
            patch(
                "scripts.session_closeout._generate_report",
                side_effect=_capture_report,
            ),
            patch(
                "scripts.session_closeout._run_script",
                side_effect=self._mock_run_success,
            ),
        ):
            run_closeout(tmp_path, dry_run=True)

        assert len(captured_report) == 1
        step_names = [s.name for s in captured_report[0].steps]
        assert "archive_event_bus" in step_names, (
            f"_step_archive_event_bus must be invoked even in dry_run=True; "
            f"steps: {step_names}"
        )

    def test_archive_event_bus_outside_emit_condition_block(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-070v: archive_event_bus must be OUTSIDE the
        `if overall_status != "FAIL" and not dry_run:` block that contains
        _emit_session_close_recorded.  This ensures archive runs unconditionally
        (same as the old order).

        We verify by checking that archive_event_bus is in report.steps even
        when dry_run=True (emit is skipped but archive must still run).
        """
        _write_work_plan(tmp_path, "WOT-2026-070v")

        captured_report: list[CloseoutReport] = []

        def _capture_report(report: CloseoutReport, project_root: Path) -> Path:
            captured_report.append(report)
            return _generated_report_path(project_root, dry_run=True)

        with (
            patch(
                "scripts.session_closeout._generate_report",
                side_effect=_capture_report,
            ),
            patch(
                "scripts.session_closeout._run_script",
                side_effect=self._mock_run_success,
            ),
        ):
            run_closeout(tmp_path, dry_run=True)

        assert len(captured_report) == 1
        step_names = [s.name for s in captured_report[0].steps]
        assert "archive_event_bus" in step_names, (
            f"archive_event_bus must run even when dry_run=True; steps: {step_names}"
        )


class TestWOT2026089eMemoryHealthStep:
    """WOT-2026-089e (P0): the memory-health step runs inside the real closeout.

    The optimization trigger used to be optional prose that an agent computed by
    hand on whatever root it had. These tests pin that the step is part of the
    sequence that runs on its own (mutation: removing the call from
    `run_closeout` turns them red), that it runs in dry-run mode too, and that a
    fired trigger is a non-blocking WARN that names the prompt to apply.
    """

    @staticmethod
    def _run(tmp_path: Path, *, dry_run: bool, health_stdout: str):
        _write_work_plan(tmp_path, "WOT-2026-089e")
        captured: list[CloseoutReport] = []
        calls: list[tuple[str, list[str]]] = []

        def _fake_run(script_name, args, project_root, timeout=120):
            calls.append((script_name, list(args)))
            stdout = health_stdout if script_name == "check_memory_health.py" else "ok"
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=stdout, stderr=""
            )

        def _capture(report: CloseoutReport, project_root: Path) -> Path:
            captured.append(report)
            return _generated_report_path(project_root, dry_run=True)

        with (
            patch("scripts.session_closeout._generate_report", side_effect=_capture),
            patch("scripts.session_closeout._run_script", side_effect=_fake_run),
        ):
            run_closeout(tmp_path, dry_run=dry_run)
        return captured[0].steps, calls

    def _assert_step_in_sequence(self, tmp_path: Path, *, dry_run: bool) -> None:
        steps, calls = self._run(tmp_path, dry_run=dry_run, health_stdout="{}")
        names = [s.name for s in steps]
        assert "memory_health" in names, names
        assert names.index("memory_health") > names.index("memory_consolidate"), names
        health_calls = [c for c in calls if c[0] == "check_memory_health.py"]
        assert len(health_calls) == 1
        assert "--project-root" in health_calls[0][1]
        assert "--json" in health_calls[0][1]

    def test_memory_health_runs_in_the_closeout_sequence(self, tmp_path: Path) -> None:
        self._assert_step_in_sequence(tmp_path, dry_run=False)

    def test_memory_health_also_runs_in_dry_run(self, tmp_path: Path) -> None:
        self._assert_step_in_sequence(tmp_path, dry_run=True)

    def test_fired_trigger_is_a_nonblocking_warn_naming_the_prompt(
        self, tmp_path: Path
    ) -> None:
        payload = {
            "motor": {
                "triggers": [
                    {"id": "d", "fired": True, "detail": "L1 1774 entradas, ruido 97%"},
                    {"id": "a", "fired": False, "detail": "L2 3/30"},
                ],
                "l1": {"parsed": 1774, "noise": 1721},
                "l2": {"rules": 30, "max_rules": 30},
            }
        }
        steps, _ = self._run(tmp_path, dry_run=True, health_stdout=json.dumps(payload))
        step = next(s for s in steps if s.name == "memory_health")
        assert step.status == "WARN"
        assert step.blocking is False
        assert "motor (d)" in step.detail
        assert "memory_optimization.md" in step.detail
        assert "(a)" not in step.detail

    def test_clean_roots_pass_and_publish_the_denominator(self, tmp_path: Path) -> None:
        payload = {
            "destino": {
                "triggers": [{"id": "a", "fired": False, "detail": "L2 17/30"}],
                "l1": {"parsed": 54, "noise": 2},
                "l2": {"rules": 17, "max_rules": 30},
            }
        }
        steps, _ = self._run(tmp_path, dry_run=True, health_stdout=json.dumps(payload))
        step = next(s for s in steps if s.name == "memory_health")
        assert step.status == "PASS"
        assert "L1 54 entries (noise 2)" in step.detail

    def test_unparseable_output_is_a_warn_not_a_silent_pass(
        self, tmp_path: Path
    ) -> None:
        steps, _ = self._run(tmp_path, dry_run=True, health_stdout="not json")
        step = next(s for s in steps if s.name == "memory_health")
        assert step.status == "WARN"
        assert "not valid JSON" in step.detail

    def test_remeasure_command_keeps_both_roots_and_drops_only_json(self) -> None:
        """The command quoted in the WARN must be runnable as printed (no --json,
        and the motor path intact)."""
        from scripts.closeout_steps.memory_health import step_memory_health

        payload = {
            "motor": {
                "triggers": [{"id": "d", "fired": True, "detail": "x"}],
                "l1": {"parsed": 1, "noise": 1},
                "l2": {"rules": 1, "max_rules": 30},
            }
        }

        def _fake(script_name, args, project_root, timeout=120):
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(payload), stderr=""
            )

        step = step_memory_health(
            Path("dest"),
            Path("motor"),
            run_script_fn=_fake,
            step_result_cls=StepResult,
        )
        assert "--project-root dest --motor-root motor" in step.detail
        assert "--json" not in step.detail


class TestWOT161nProposal:
    """[NON-REVERSE-CLASSICAL: redireccion de contrato a p7_retire]."""

    def _project(
        self, root: Path, *, with_arranque: bool, recent: bool = False
    ) -> Path:
        arranques = root / "orchestrator_pipeline" / "arranques"
        arranques.mkdir(parents=True)
        collaboration = root / ".agent" / "collaboration"
        collaboration.mkdir(parents=True)
        (collaboration / "backlog.md").write_text("", encoding="utf-8")
        if with_arranque:
            candidate = arranques / "ARRANQUE_wrapper.md"
            candidate.write_text("wrapper\n", encoding="utf-8")
            if not recent:
                old = candidate.stat().st_mtime - 8 * 86400
                os.utime(candidate, (old, old))
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            ["git", "-C", str(root), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(root), "config", "user.name", "test"], check=True
        )
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True
        )
        return root

    def test_wrapper_real_passes_and_keeps_origin_file(self, tmp_path: Path) -> None:
        project = self._project(tmp_path / "with_file", with_arranque=True)
        script_dir = str(Path(__file__).resolve().parents[1] / "scripts")
        with patch.object(session_closeout, "SCRIPTS_DIR", script_dir):
            result = session_closeout._step_archive_arranques(project, False)
        assert result.status == "PASS"
        assert "proposed=1" in result.detail
        assert (
            project / "orchestrator_pipeline" / "arranques" / "ARRANQUE_wrapper.md"
        ).exists()

    def test_wrapper_real_zero_candidates_passes(self, tmp_path: Path) -> None:
        project = self._project(tmp_path / "empty", with_arranque=True, recent=True)
        with patch.object(
            session_closeout,
            "SCRIPTS_DIR",
            str(Path(__file__).resolve().parents[1] / "scripts"),
        ):
            result = session_closeout._step_archive_arranques(project, False)
        assert result.status == "PASS"
        assert result.detail == "nada que proponer"


_060o_BODY = (
    b"# Work Plan\n\n## Metadata\n- **ID:** WOT-2026-901a\n"
    b"- **Estado:** COMPLETED\n\ntexto\n"
)
_060o_MARK_PREFIX = b"- **Anotado por el cierre:**"


def _060o_plan(root: Path, data: bytes) -> Path:
    """Create the WOT-2026-060o plan fixture with exact bytes."""
    path = root / ".agent" / "collaboration" / "work_plan.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _060o_marks(path: Path) -> list[bytes]:
    """Return certification-mark lines from a byte-for-byte plan fixture."""
    return [
        line
        for line in path.read_bytes().splitlines()
        if line.startswith(_060o_MARK_PREFIX)
    ]


def _060o_sha(data: bytes) -> str:
    """Calculate the fixture digest independently from production code."""
    import hashlib

    return hashlib.sha256(data).hexdigest()[:12]


def _060o_tree(root: Path) -> dict[str, bytes]:
    """Snapshot every fixture file below a temporary project root."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _060o_step(
    root: Path, steps: tuple[StepResult, ...] = (), dry_run: bool = False
) -> StepResult:
    """Run only the certification step against a supplied report state."""
    report = CloseoutReport(steps=list(steps))
    return session_closeout._step_mark_work_plan_certified(root, report, dry_run)


def test_060o_c01_archived_plan_is_marked_and_no_longer_stale(tmp_path: Path) -> None:
    """DoD c-01 Before archive exists; During mark; After fallback is not stale."""
    _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    result = _060o_step(tmp_path)
    assert CloseoutReport().overall_status != "FAIL"
    assert result.status == "PASS"
    assert len(_060o_marks(tmp_path / ".agent/collaboration/work_plan.md")) == 1
    assert _resolve_tickets(tmp_path, None) == ([], "no tickets found")


def test_060o_c02_unmarked_archived_plan_is_stale(tmp_path: Path) -> None:
    """DoD c-02 Before archive exists; During resolve; After stale marker appears."""
    _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    tickets, source = _resolve_tickets(tmp_path, None)
    assert tickets == []
    assert STALE_WORK_PLAN_MARKER in source


def test_060o_c03_terminal_event_marks_plan(tmp_path: Path) -> None:
    """DoD c-03 Before terminal event exists; During mark; After one marker is present."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_events_file(
        tmp_path,
        [
            _make_event(
                "STATE_CHANGED",
                "WOT-2026-901a",
                "2026-12-27T10:00:00+00:00",
                1,
                payload={"from_state": "READY_TO_CLOSE", "to_state": "COMPLETED"},
            )
        ],
    )
    result = _060o_step(tmp_path)
    assert CloseoutReport().overall_status != "FAIL"
    assert result.status == "PASS"
    assert len(_060o_marks(plan)) == 1


def test_060o_c05_live_plan_is_skipped_without_writing(tmp_path: Path) -> None:
    """DoD c-05 Before nonterminal event exists; During skip; After bytes are unchanged."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_events_file(
        tmp_path,
        [
            _make_event(
                "STATE_CHANGED",
                "WOT-2026-901a",
                "2026-12-27T10:00:00+00:00",
                1,
                payload={"from_state": "IN_PROGRESS", "to_state": "IN_PROGRESS"},
            )
        ],
    )
    before = _060o_tree(tmp_path)
    result = _060o_step(tmp_path)
    assert result.status == "SKIP"
    assert "WOT-2026-901a" in result.detail
    assert _060o_tree(tmp_path) == before
    assert plan.read_bytes() == _060o_BODY


def test_060o_c06a_missing_plan_is_skipped_without_creating_one(tmp_path: Path) -> None:
    """DoD c-06 Before archive exists; During no-plan skip; After plan is absent."""
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = _060o_tree(tmp_path)
    result = _060o_step(tmp_path)
    assert result.status == "SKIP"
    assert not (tmp_path / ".agent/collaboration/work_plan.md").exists()
    assert _060o_tree(tmp_path) == before


def test_060o_c06b_plan_without_id_is_skipped_without_writing(tmp_path: Path) -> None:
    """DoD c-06 Before archive and no-ID plan exist; During skip; After bytes persist."""
    plan = _060o_plan(tmp_path, b"# Work Plan\n- **Estado:** COMPLETED\n")
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = _060o_tree(tmp_path)
    result = _060o_step(tmp_path)
    assert result.status == "SKIP"
    assert _060o_tree(tmp_path) == before
    assert plan.read_bytes() == b"# Work Plan\n- **Estado:** COMPLETED\n"


def test_060o_c08_current_manual_mark_makes_active_ticket_none(tmp_path: Path) -> None:
    """DoD c-08 Before a hand-written current mark exists; During read; After active is none."""
    body = _060o_BODY
    marker = (
        b"- **Anotado por el cierre:** WOT-2026-901a sha256="
        + _060o_sha(body).encode()
        + b" (2026-12-27)\n"
    )
    _060o_plan(tmp_path, body + marker)
    assert session_closeout._read_plan_ticket_id(tmp_path) == "WOT-2026-901a"
    assert session_closeout._resolve_active_ticket(tmp_path) is None


def test_060o_c09_wrong_id_and_edits_invalidate_mark(tmp_path: Path) -> None:
    """DoD c-09 Before three marked variants exist; During resolve; After each returns the plan ID."""
    body = _060o_BODY
    correct_sha = _060o_sha(body)
    wrong_id = (
        f"- **Anotado por el cierre:** WOT-2026-902b sha256={correct_sha} "
        "(2026-12-27)\n"
    ).encode()
    _060o_plan(tmp_path, body + wrong_id)
    assert session_closeout._resolve_active_ticket(tmp_path) == "WOT-2026-901a"

    changed_id = (
        body.replace(b"WOT-2026-901a", b"WOT-2026-902b")
        + (
            f"- **Anotado por el cierre:** WOT-2026-901a sha256={correct_sha} "
            "(2026-12-27)\n"
        ).encode()
    )
    _060o_plan(tmp_path, changed_id)
    assert session_closeout._resolve_active_ticket(tmp_path) == "WOT-2026-902b"

    changed_state = (
        body.replace(b"COMPLETED", b"APPROVED")
        + (
            f"- **Anotado por el cierre:** WOT-2026-901a sha256={correct_sha} "
            "(2026-12-27)\n"
        ).encode()
    )
    _060o_plan(tmp_path, changed_state)
    assert session_closeout._resolve_active_ticket(tmp_path) == "WOT-2026-901a"


def test_060o_c10a_replace_failure_warns_and_cleans_temp(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD c-10 Before archived plan exists; During replace fails; After bytes and temp set persist."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = _060o_tree(tmp_path)
    called: list[tuple[Path, Path]] = []

    def fail_replace(source: Path, destination: Path) -> None:
        called.append((source, destination))
        raise OSError("boom")

    monkeypatch.setattr(session_closeout.os, "replace", fail_replace)
    result = _060o_step(tmp_path)
    assert result.status == "WARN"
    assert "boom" in result.detail
    assert called and called[0][1] == plan
    assert _060o_tree(tmp_path) == before
    assert not list(plan.parent.glob(f".{plan.name}.*.tmp"))


def test_060o_c10b_invalid_utf8_warns_and_reader_raises(tmp_path: Path) -> None:
    """DoD c-10 Before invalid UTF-8 plan exists; During read; After WARN and UnicodeDecodeError are observed."""
    plan = _060o_plan(tmp_path, b"- **ID:** WOT-2026-901a\n\xff")
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = _060o_tree(tmp_path)
    result = _060o_step(tmp_path)
    assert result.status == "WARN"
    assert _060o_tree(tmp_path) == before
    with pytest.raises(UnicodeDecodeError):
        session_closeout._read_plan_ticket_id(tmp_path)
    assert plan.read_bytes() == before[".agent/collaboration/work_plan.md"]


def test_060o_c10c_marker_in_prefix_warns_without_writing(tmp_path: Path) -> None:
    """DoD c-10c Before the only ID shares a marker line; During insertion; After WARN and unchanged tree."""
    plan = _060o_plan(
        tmp_path,
        b"# Work Plan\n\n- **Anotado por el cierre:** **ID:** WOT-2026-901a\n",
    )
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = _060o_tree(tmp_path)
    result = _060o_step(tmp_path)
    assert result.status == "WARN"
    assert "WOT-2026-901a" in result.detail
    assert _060o_tree(tmp_path) == before
    assert plan.read_bytes() == before[".agent/collaboration/work_plan.md"]


def test_060o_c10d_invalid_utf8_archived_backlog_warns_without_writing(
    tmp_path: Path,
) -> None:
    """DoD c-10d Before archive is invalid UTF-8; During evidence read; After WARN and unchanged tree."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_bytes(b"# Backlog\n\xff")
    before = _060o_tree(tmp_path)
    result = _060o_step(tmp_path)
    assert result.status == "WARN"
    assert "codec" in result.detail or "UTF-8" in result.detail
    assert _060o_tree(tmp_path) == before
    assert plan.read_bytes() == _060o_BODY


def test_060o_c11_fail_dry_run_and_nonblocking_fail_obey_policy(tmp_path: Path) -> None:
    """DoD c-11 Before archived plan exists; During three report modes; After only nonblocking WARN marks."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = _060o_tree(tmp_path)
    blocking = _060o_step(tmp_path, (StepResult("gate", "FAIL", blocking=True),))
    assert blocking.status == "SKIP"
    assert _060o_tree(tmp_path) == before

    dry_run = _060o_step(tmp_path, dry_run=True)
    assert dry_run.status == "SKIP"
    assert _060o_tree(tmp_path) == before

    report_steps = (StepResult("informational", "FAIL", blocking=False),)
    report = CloseoutReport(steps=list(report_steps))
    assert report.overall_status != "FAIL"
    marked = session_closeout._step_mark_work_plan_certified(tmp_path, report, False)
    assert marked.status == "PASS"
    assert len(_060o_marks(plan)) == 1


def test_060o_c01b_mark_format_inserts_one_line_without_changing_metadata(
    tmp_path: Path,
) -> None:
    """DoD c-01 format Before archived plan exists; During mark; After exact insertion and metadata remain once."""
    import re

    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    report = CloseoutReport()
    assert report.overall_status != "FAIL"
    result = session_closeout._step_mark_work_plan_certified(tmp_path, report, False)
    assert result.status == "PASS"
    marked = plan.read_bytes()
    line1 = b"- **ID:** WOT-2026-901a\n"
    prefix, suffix = _060o_BODY.split(line1, 1)
    marker = re.search(
        rb"- \*\*Anotado por el cierre:\*\* WOT-2026-901a sha256="
        + _060o_sha(_060o_BODY).encode()
        + rb" \(\d{4}-\d{2}-\d{2}\)\n",
        marked,
    )
    assert marker is not None
    assert marked[: marker.start()] == prefix + line1
    assert marked[marker.end() :] == suffix
    assert len(_060o_marks(plan)) == 1
    assert marked.count(b"**ID:**") == 1
    assert marked.count(b"Estado:") == 1


def _060o_close(root: Path, monkeypatch, **kwargs) -> tuple[int, CloseoutReport]:
    """Run the real closeout while retaining its pre-report step snapshot."""
    import runtime.motor_link

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root.parent))
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    motor_root = root / "empty-motor"
    motor_root.mkdir()
    captured: list[CloseoutReport] = []
    original_generate_report = session_closeout._generate_report

    def capture_report(report: CloseoutReport, project_root: Path) -> Path:
        captured.append(
            CloseoutReport(
                session_start=report.session_start,
                session_end=report.session_end,
                tickets=list(report.tickets),
                steps=list(report.steps),
                dry_run=report.dry_run,
                skip_slow=report.skip_slow,
            )
        )
        return original_generate_report(report, project_root)

    with (
        patch("scripts.session_closeout._run_script", side_effect=_success_runner),
        patch.object(runtime.motor_link, "resolve_motor_root", return_value=motor_root),
        patch("scripts.session_closeout._generate_report", side_effect=capture_report),
    ):
        rc = run_closeout(root, skip_slow=True, **kwargs)
    assert captured
    return rc, captured[0]


def test_060o_c04_plan_id_wins_over_explicit_ticket(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD c-04 Before another explicit ID exists; During close; After plan ID marks."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    rc, report = _060o_close(tmp_path, monkeypatch, explicit_tickets=["WOT-2026-902b"])
    assert report.overall_status != "FAIL"
    assert rc == 0
    assert len(_060o_marks(plan)) == 1
    assert b"WOT-2026-901a" in _060o_marks(plan)[0]
    assert b"WOT-2026-902b" not in _060o_marks(plan)[0]


def test_060o_c07_unmarked_stale_plan_fails_closeout(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD c-07 Before stale plan exists; During close; After resolve fails and bytes persist."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = plan.read_bytes()
    rc, report = _060o_close(tmp_path, monkeypatch)
    resolve = next(step for step in report.steps if step.name == "resolve_tickets")
    mark = next(
        step for step in report.steps if step.name == "mark_work_plan_certified"
    )
    assert rc == 1
    assert report.overall_status == "FAIL"
    assert resolve.status == "FAIL"
    assert mark.status == "SKIP"
    assert plan.read_bytes() == before


def test_060o_c11b_dry_run_skips_mark_and_preserves_plan(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD c-11 Before archived plan exists; During dry-run; After mark skips and bytes persist."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before = plan.read_bytes()
    rc, report = _060o_close(
        tmp_path,
        monkeypatch,
        dry_run=True,
        explicit_tickets=["WOT-2026-902b"],
    )
    mark = next(
        step for step in report.steps if step.name == "mark_work_plan_certified"
    )
    assert rc == 0
    assert report.overall_status != "FAIL"
    assert mark.status == "SKIP"
    assert plan.read_bytes() == before


@pytest.mark.parametrize(
    "variant", ["split_id", "line_separators"], ids=["split", "separators"]
)
def test_060o_c12e_id_line_and_non_line_separators(
    tmp_path: Path, variant: str
) -> None:
    """DoD c-12e Before unusual plan lines exist; During mark; After one real mark is inserted."""
    if variant == "split_id":
        body = b"# Work Plan\n\n- **ID:**\n  WOT-2026-901a\n- **Estado:** COMPLETED\n"
    else:
        body = (
            b"# Work Plan\n\n- **ID:** WOT-2026-901a\n"
            b"- **Estado:** COMPLETED\ntexto\x0c\xe2\x80\xa8- **Anotado por el cierre:** nota\n"
        )
    plan = _060o_plan(tmp_path, body)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    result = _060o_step(tmp_path)
    assert result.status == "PASS"
    assert len(_060o_marks(plan)) == 1
    marked = plan.read_bytes()
    if variant == "split_id":
        assert b"- **ID:**\n  WOT-2026-901a\n- **Anotado" in marked
    else:
        assert b"texto\x0c\xe2\x80\xa8- **Anotado por el cierre:** nota" in marked
    assert session_closeout._resolve_active_ticket(tmp_path) is None


def test_060o_c12a_crlf_is_preserved_and_second_pass_is_noop(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD c-12a Before CRLF plan exists; During two marks; After bytes and line endings are stable."""
    body = _060o_BODY.replace(b"\n", b"\r\n")
    plan = _060o_plan(tmp_path, body)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    first = _060o_step(tmp_path)
    assert first.status == "PASS"
    marked = plan.read_bytes()
    assert len(_060o_marks(plan)) == 1
    assert marked.count(b"\n") == marked.count(b"\r\n")
    assert marked.replace(_060o_marks(plan)[0] + b"\r\n", b"") == body
    with patch.object(
        session_closeout.os, "replace", wraps=session_closeout.os.replace
    ) as replace:
        second = _060o_step(tmp_path)
    assert second.status == "PASS"
    assert plan.read_bytes() == marked
    replace.assert_not_called()
    assert session_closeout._resolve_active_ticket(tmp_path) is None


def test_060o_c12b_crlf_replaces_one_stale_mark(tmp_path: Path) -> None:
    """DoD c-12b Before CRLF plan has a stale mark; During mark; After one current mark remains."""
    body = _060o_BODY.replace(b"\n", b"\r\n")
    old = (
        b"- **Anotado por el cierre:** WOT-2026-901a sha256="
        + b"0" * 12
        + b" (2026-12-27)\r\n"
    )
    plan = _060o_plan(tmp_path, body + old)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    result = _060o_step(tmp_path)
    assert result.status == "PASS"
    assert len(_060o_marks(plan)) == 1
    assert _060o_sha(_060o_BODY) in plan.read_bytes().decode("utf-8")
    assert b"0" * 12 not in plan.read_bytes()
    marked = plan.read_bytes()
    assert marked.count(b"\n") == marked.count(b"\r\n")
    assert marked.replace(_060o_marks(plan)[0] + b"\r\n", b"", 1) == _060o_BODY.replace(
        b"\n", b"\r\n"
    )


@pytest.mark.parametrize(
    "body",
    [
        b"# Work Plan\n\n- **ID:** WOT-2026-901a\ntexto",
        b"# Work Plan\n\n- **ID:** WOT-2026-901a",
        b"# Work Plan\r\n\r\n- **ID:** WOT-2026-901a",
        b"# Work Plan\n\n- **ID:** WOT-2026-901a\n"
        b"- **Anotado por el cierre:** WOT-2026-901a sha256="
        b"000000000000 (2026-12-27)",
    ],
    ids=["texto_final", "id_ultima", "id_ultima_crlf", "id_ultima_marca_vieja"],
)
def test_060o_c12c_no_final_newline_is_preserved(body: bytes, tmp_path: Path) -> None:
    """DoD c-12c Before an EOF-without-newline plan exists; During mark; After EOF and body are preserved."""
    clean = body
    if body.endswith(
        b"- **Anotado por el cierre:** WOT-2026-901a sha256=000000000000 (2026-12-27)"
    ):
        clean = b"# Work Plan\n\n- **ID:** WOT-2026-901a"
    plan = _060o_plan(tmp_path, body)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    result = _060o_step(tmp_path)
    assert result.status == "PASS"
    marked = plan.read_bytes()
    assert len(_060o_marks(plan)) == 1
    assert not marked.endswith(b"\n")
    marker = _060o_marks(plan)[0]
    recovered = marked.replace(marker + b"\r\n", b"", 1)
    recovered = recovered.replace(marker + b"\n", b"", 1)
    recovered = recovered.replace(b"\r\n" + marker, b"", 1)
    recovered = recovered.replace(b"\n" + marker, b"", 1)
    recovered = recovered.replace(b"\r" + marker, b"", 1)
    recovered = recovered.replace(marker, b"", 1)
    assert recovered == clean
    if body == b"# Work Plan\r\n\r\n- **ID:** WOT-2026-901a":
        assert b"\n" not in marked.replace(b"\r\n", b"")
    assert session_closeout._resolve_active_ticket(tmp_path) is None
    before_second = plan.read_bytes()
    second = _060o_step(tmp_path)
    assert second.status == "PASS"
    assert plan.read_bytes() == before_second


def test_060o_c12d_first_plan_id_receives_the_mark(tmp_path: Path) -> None:
    """DoD c-12d Before two IDs exist; During mark; After the first ID is certified."""
    body = (
        b"# Work Plan\n\n- **ID:** WOT-2026-901a\n"
        b"- **Estado:** COMPLETED\n\n## Next\n"
        b"- **ID:** WOT-2026-902b\n"
    )
    plan = _060o_plan(tmp_path, body)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    result = _060o_step(tmp_path)
    assert result.status == "PASS"
    assert len(_060o_marks(plan)) == 1
    line1 = b"- **ID:** WOT-2026-901a\n"
    linea = _060o_marks(plan)[0]
    assert re.fullmatch(
        rb"- \*\*Anotado por el cierre:\*\* WOT-2026-901a sha256="
        + _060o_sha(body).encode()
        + rb" \(\d{4}-\d{2}-\d{2}\)",
        linea,
    )
    assert plan.read_bytes() == body.replace(line1, line1 + linea + b"\n", 1)
    assert session_closeout._resolve_active_ticket(tmp_path) is None


def test_060o_c13_mark_does_not_change_other_readers(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD c-13 Before archived plan exists; During readers before and after mark; After all values match."""
    import scripts.get_launcher_state as launcher_state

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / ".agent"))
    import state_validation

    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    before_text = plan.read_text(encoding="utf-8")
    before = (
        launcher_state.derive_launcher_state(tmp_path)["ticket_id"],
        launcher_state.derive_launcher_state(tmp_path)["state"],
        next(line for line in before_text.splitlines() if "**ID:**" in line),
        state_validation.get_status(before_text, "**Estado:**"),
    )
    result = _060o_step(tmp_path)
    assert result.status == "PASS"
    after_text = plan.read_text(encoding="utf-8")
    after = (
        launcher_state.derive_launcher_state(tmp_path)["ticket_id"],
        launcher_state.derive_launcher_state(tmp_path)["state"],
        next(line for line in after_text.splitlines() if "**ID:**" in line),
        state_validation.get_status(after_text, "**Estado:**"),
    )
    assert before == after
    assert before[0] == "WOT-2026-901a"
    assert before[1] == "COMPLETED"
    assert before[2] == "- **ID:** WOT-2026-901a"
    assert before[3] == "COMPLETED"
    assert len(_060o_marks(plan)) == 1


def test_060o_c14_mark_is_in_report_after_git_clean(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD c-14 Before archived plan exists; During close; After report and step order include certification."""
    plan = _060o_plan(tmp_path, _060o_BODY)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    rc, report = _060o_close(tmp_path, monkeypatch, explicit_tickets=["WOT-2026-902b"])
    assert report.overall_status != "FAIL"
    assert rc == 0
    report_path = tmp_path / REPORT_REL
    assert "| mark_work_plan_certified | PASS |" in report_path.read_text(
        encoding="utf-8"
    )
    assert len(_060o_marks(plan)) == 1
    names = [step.name for step in report.steps]
    assert names.index("mark_work_plan_certified") == names.index("git_clean") + 1


def test_060o_c15_review_rotation_keeps_active_entry_with_mark(
    tmp_path: Path,
) -> None:
    """DoD c-15 Before equal queues differ only by plan mark; During rotation; After active entry and bytes match."""
    plain = tmp_path / "plain"
    marked = tmp_path / "marked"
    active = "---\n\n## WOT-2026-901a\n**Plan ID:** WOT-2026-901a\n"
    entries = [active] + [
        f"## WOT-2026-{index:03d}x\n**Plan ID:** WOT-2026-{index:03d}x\n"
        for index in range(1, session_closeout.KEEP_ENTRIES + 3)
    ]
    queue = "# Review Queue\n\n" + "\n---\n".join(entries)
    for root in (plain, marked):
        _060o_plan(root, _060o_BODY)
        _write_archived_backlog(root, "WOT-2026-901a")
        queue_path = root / session_closeout.REVIEW_QUEUE_REL
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        queue_path.write_text(queue, encoding="utf-8")
    assert _060o_step(marked).status == "PASS"
    plain_result = session_closeout._step_rotate_review_queue(plain, False)
    marked_result = session_closeout._step_rotate_review_queue(marked, False)
    plain_queue = (plain / session_closeout.REVIEW_QUEUE_REL).read_bytes()
    marked_queue = (marked / session_closeout.REVIEW_QUEUE_REL).read_bytes()
    assert plain_result.status == "PASS"
    assert marked_result.status == "PASS"
    assert b"**Plan ID:** WOT-2026-901a" in plain_queue
    assert b"**Plan ID:** WOT-2026-901a" in marked_queue
    assert b"**Plan ID:** WOT-2026-001x" not in plain_queue
    assert plain_queue == marked_queue


def test_060o_c16_current_mark_wins_and_old_mark_is_removed(tmp_path: Path) -> None:
    """DoD c-16 Before stale then current marks exist; During read and rewrite; After one current mark remains."""
    body = _060o_BODY
    old = (
        b"- **Anotado por el cierre:** WOT-2026-901a sha256="
        + b"0" * 12
        + b" (2026-12-27)\n"
    )
    current = (
        b"- **Anotado por el cierre:** WOT-2026-901a sha256="
        + _060o_sha(body).encode()
        + b" (2026-12-27)\n"
    )
    plan = _060o_plan(tmp_path, body + old + current)
    _write_archived_backlog(tmp_path, "WOT-2026-901a")
    assert session_closeout._resolve_active_ticket(tmp_path) is None
    result = _060o_step(tmp_path)
    assert result.status == "PASS"
    marks = _060o_marks(plan)
    assert len(marks) == 1
    assert _060o_sha(body).encode() in marks[0]
    assert b"0" * 12 not in marks[0]
