"""Minimal tests for agent_controller.py canonical functions.

Only tests functions that exist in the canonical controller:
- read_file
- write_file
- validate_state_files
- determine_next_action
- should_overwrite_turn
- update_log_status
- run_quality_gates

Full test suite for removed functions (normalize_*, mark_*, perform_*,
request_*, get_rejection_*, publish_*) can be restored when those
functions are implemented.
"""

import ast
import hashlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest


# Add .agent to path for imports
PROJECT_ROOT = Path(__file__).parent.parent
agent_dir = PROJECT_ROOT / ".agent"
if str(agent_dir) not in sys.path:
    sys.path.insert(0, str(agent_dir))

import agent_controller  # noqa: E402
import motor_checkpoint  # noqa: E402
from agent_controller import (  # noqa: E402
    determine_next_action,
    read_file,
    run_quality_gates,
    should_overwrite_turn,
    update_log_status,
    validate_state_files,
    write_file,
)
from runtime.project_root import clear_cache, resolve_project_root  # noqa: E402


def test_main_restores_project_root_after_success(monkeypatch, tmp_path):
    previous = str(tmp_path / "previous")
    producer = tmp_path / "producer"
    producer.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", previous)
    monkeypatch.setattr(agent_controller, "_handle_validate", lambda *args, **kwargs: 0)
    monkeypatch.setattr(
        sys,
        "argv",
        ["agent_controller.py", "--validate", "--project-root", str(producer)],
    )

    assert agent_controller.main() == 0
    assert agent_controller.os.environ["AGENT_PROJECT_ROOT"] == previous


def test_main_restores_project_root_after_system_exit(monkeypatch, tmp_path):
    previous = str(tmp_path / "previous")
    producer = tmp_path / "producer"
    producer.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", previous)
    monkeypatch.setattr(
        agent_controller,
        "_ensure_runtime_dirs",
        lambda: (_ for _ in ()).throw(SystemExit(23)),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["agent_controller.py", "--validate", "--project-root", str(producer)],
    )

    with pytest.raises(SystemExit, match="23"):
        agent_controller.main()
    assert agent_controller.os.environ["AGENT_PROJECT_ROOT"] == previous


def test_main_clears_project_root_cache_after_restore(monkeypatch, tmp_path):
    producer = tmp_path / "producer"
    producer.mkdir()
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    clear_cache()
    monkeypatch.setattr(agent_controller, "_handle_validate", lambda *args, **kwargs: 0)
    monkeypatch.setattr(
        sys,
        "argv",
        ["agent_controller.py", "--validate", "--project-root", str(producer)],
    )

    assert agent_controller.main() == 0
    present = "AGENT_PROJECT_ROOT" in agent_controller.os.environ
    assert not present
    assert resolve_project_root() == PROJECT_ROOT.resolve()


def test_agent_controller_help_lists_critical_flags() -> None:
    controller = PROJECT_ROOT / ".agent" / "agent_controller.py"
    result = subprocess.run(
        [sys.executable, str(controller), "--help"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    for flag in (
        "--mark-ready",
        "--validate",
        "--manager-approve <ticket>",
        "--request-changes <ticket>",
        # WOT-2026-013u: reopen consumes a ticket, so the help must show <ticket>.
        "--reopen-terminal-ticket <ticket>",
        "--resume-human-gate",
        "--bootstrap-ticket",
        "--escalate-human-gate",
        "--pre-handoff",
    ):
        assert flag in result.stdout
    # WOT-2026-013u: help must document BOTH the positional and the --ticket form
    # for ticket actions, so neither is silently the only supported one.
    assert "--ticket <id>" in result.stdout
    assert "positional" in result.stdout
    assert "Traceback" not in result.stderr
    assert "error:" not in result.stderr.lower()


# WOT-2026-013u: shared helper that exercises the REAL CLI dispatch (subprocess),
# not the internal handlers, so the barriers cover the actual --ticket parser.
#
# Hermetic: the helper builds its OWN throwaway project-root with a placeholder
# work_plan (no active ticket), so the barrier does NOT depend on the live
# dogfooding workspace state. The marker is "No ticket_id provided": it appears
# ONLY when the parser fails to capture the ticket (the pre-fix inverted-condition
# symptom, emitted BEFORE any work_plan lookup). When the parser captures the
# ticket, the flow proceeds to the ticket lookup and emits a DIFFERENT error
# (e.g. "No active ticket found in work_plan.md"), so the absence of
# "No ticket_id provided" is a robust, state-independent signal that the ticket
# was parsed. asserting on downstream errors like "does not match active ticket"
# is FRAGILE because it depends on what ticket the work_plan holds.
_NOT_PARSED_MARKER = "No ticket_id provided"
_FAKE_TICKET = "WOT-TEST-013U-001"


def _run_controller_hermetic(*args: str) -> subprocess.CompletedProcess:
    controller = PROJECT_ROOT / ".agent" / "agent_controller.py"
    with tempfile.TemporaryDirectory() as tmp:
        collab = Path(tmp) / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        # Placeholder work_plan with NO active ticket -> deterministic downstream
        # error, independent of the live workspace.
        (collab / "work_plan.md").write_text(
            "# Plan de Trabajo\n\nNo active ticket here.\n", encoding="utf-8"
        )
        return subprocess.run(
            [
                sys.executable,
                str(controller),
                *args,
                "--json",
                "--force",
                "--project-root",
                tmp,
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )


def _assert_ticket_parsed(result: subprocess.CompletedProcess) -> None:
    """The parser captured the ticket iff "No ticket_id provided" is absent."""
    combined = result.stdout + result.stderr
    assert _NOT_PARSED_MARKER not in combined, combined


def _assert_ticket_not_parsed(result: subprocess.CompletedProcess) -> None:
    combined = result.stdout + result.stderr
    assert _NOT_PARSED_MARKER in combined, combined


def test_ticket_parser_reads_control_flag_before_positional_fallback() -> None:
    """--manager-approve --ticket <id> must capture the id via the --ticket parser.

    Mutation barrier: reintroducing the inverted condition
    `idx + 1 >= len(sys.argv)` makes ticket_id stay None, so "No ticket_id
    provided" reappears and this test FAILS. Hermetic: own tmp project-root.
    """
    _assert_ticket_parsed(
        _run_controller_hermetic("--manager-approve", "--ticket", _FAKE_TICKET)
    )


def test_ticket_parser_omitted_reports_no_ticket() -> None:
    """Negative control: with NO ticket at all, the parser reports it (proves the
    marker is real and not vacuously absent)."""
    _assert_ticket_not_parsed(_run_controller_hermetic("--manager-approve"))


def test_reopen_terminal_ticket_accepts_ticket_flag() -> None:
    """--reopen-terminal-ticket --ticket <id> must capture the id (parser path)."""
    _assert_ticket_parsed(
        _run_controller_hermetic("--reopen-terminal-ticket", "--ticket", _FAKE_TICKET)
    )


def test_reopen_terminal_ticket_positional_still_supported() -> None:
    """Backward-compat: the positional form must keep working (not deprecated)."""
    _assert_ticket_parsed(
        _run_controller_hermetic("--reopen-terminal-ticket", _FAKE_TICKET)
    )


def _run_validate_with_agents_json(role_mapping: dict, extra: dict | None = None):
    """Hermetic: --validate --json over a tmp project-root con un agents.json dado.

    Escribe un agents.json minimo valido con el role_mapping/extra pedidos en un
    project-root de usar-y-tirar y corre el CLI REAL (--validate --project-root).
    Devuelve el CompletedProcess. No depende del workspace de dogfooding.
    """
    controller = PROJECT_ROOT / ".agent" / "agent_controller.py"
    with tempfile.TemporaryDirectory() as tmp:
        cfg_dir = Path(tmp) / ".agent" / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        collab = Path(tmp) / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "work_plan.md").write_text(
            "# Plan de Trabajo\n\nNo active ticket here.\n", encoding="utf-8"
        )
        cfg = {
            "schema_version": "1.4",
            "backends": {
                "claude": {
                    "executable": "claude",
                    "args": ["run"],
                    "discovery": {"method": "path_only"},
                }
            },
            "role_assignments": {"BUILDER": "claude"},
            "role_mapping": role_mapping,
        }
        if extra:
            cfg.update(extra)
        (cfg_dir / "agents.json").write_text(json.dumps(cfg), encoding="utf-8")
        return subprocess.run(
            [
                sys.executable,
                str(controller),
                "--validate",
                "--json",
                "--project-root",
                tmp,
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )


def test_validate_wires_agents_json_schema_fail_closed() -> None:
    """WOT-2026-026j D4: --validate FALLA (exit!=0) ante role_mapping fuera del enum.

    Barrera CABLEADA: la barrera de schema fail-closed de agents_config debe
    morder desde el gate self-service (--validate), no solo en el load de runtime.
    Mutation: si se desconecta el bloque agents_config_schema de _handle_validate,
    'foo' pasa y este test cae. El caso valido asegura que no es un falso-rojo.
    """
    # El tmp project-root tiene otros errores de estado (no hay ticket activo),
    # asi que aislamos la barrera POR SU CLAVE, no por el exit total: un config
    # valido NO produce el error agents_config_schema; uno invalido SI.
    ok = _run_validate_with_agents_json({"manager": {"backend": "claude"}})
    assert "agents_config_schema" not in ok.stdout, ok.stdout

    bad = _run_validate_with_agents_json(
        {"manager": {"backend": "claude"}, "foo": {"backend": "claude"}}
    )
    assert bad.returncode != 0
    assert "agents_config_schema" in bad.stdout


class TestReadFile:
    """Test read_file handles filesystem correctly."""

    def test_read_file_existing_path(self, tmp_path):
        """read_file returns content from existing file."""
        test_file = tmp_path / "test.txt"
        test_file.write_text("test content")

        result = read_file(test_file)
        assert result == "test content"

    def test_read_file_missing_path(self, tmp_path):
        """read_file returns empty string for missing file."""
        missing_file = tmp_path / "missing.txt"

        result = read_file(missing_file)
        assert result == ""


class TestWriteFile:
    """Test write_file creates and updates files."""

    def test_write_file_creates_new(self, tmp_path):
        """write_file creates new file with content."""
        test_file = tmp_path / "new.txt"
        write_file(test_file, "new content")

        assert test_file.exists()
        assert test_file.read_text() == "new content"

    def test_write_file_overwrites_existing(self, tmp_path):
        """write_file overwrites existing file."""
        test_file = tmp_path / "existing.txt"
        test_file.write_text("old content")

        write_file(test_file, "new content")

        assert test_file.read_text() == "new content"

    def test_write_file_creates_parent_dirs(self, tmp_path):
        """write_file creates parent directories if needed."""
        test_file = tmp_path / "subdir" / "nested" / "file.txt"
        write_file(test_file, "nested content")

        assert test_file.exists()
        assert test_file.read_text() == "nested content"


class TestValidateStateFiles:
    """Test validate_state_files checks state consistency."""

    def test_validate_returns_dict_with_keys(self):
        """validate_state_files returns proper error dict structure."""
        with patch("agent_controller.read_file", return_value=""):
            errors = validate_state_files()

        # Should have these keys
        assert "work_plan.md" in errors
        assert "execution_log.md" in errors
        assert "TURN.md" in errors
        assert "consistency" in errors

    def test_validate_detects_missing_section(self):
        """validate_state_files detects missing required sections."""
        with (
            patch("agent_controller.read_file", return_value="# Empty file\n"),
            patch(
                "agent_controller.TURN_FILE",
                MagicMock(exists=MagicMock(return_value=True)),
            ),
        ):
            errors = validate_state_files()

        # Should detect missing sections
        assert len(errors["TURN.md"]) > 0 or len(errors["consistency"]) > 0

    def test_validate_accepts_seed_neutral_motor_state(self, monkeypatch):
        """The portable motor seed with no active ticket must validate cleanly."""
        seed_plan = (
            "# Work Plan - Seed\n\n"
            "## Metadata\n"
            "- **ID:** none\n"
            "- **Estado:** READY_TO_START\n"
            "- **deliverable_type:** code\n"
            "- **Titulo:** Seed neutral del motor\n"
            "- **Asignado a:** Manager\n"
        )
        seed_log = "# Execution Log - Seed\n\n**Estado:** READY_TO_START\n"
        seed_turn = (
            "# TURNO ACTUAL\n\n"
            "## Agente Activo\n\n"
            "| Campo | Valor |\n"
            "|-------|-------|\n"
            "| **ROL** | **MANAGER** |\n"
            "| **Plan ID** | none |\n"
            "| **Tipo** | SEED |\n"
            "| **Accion** | WAIT |\n"
        )
        seed_state = "ACTIVE_TICKET: none\nSTATUS: READY_TO_START\n"

        def fake_read(path):
            name = str(path)
            if name.endswith("work_plan.md"):
                return seed_plan
            if name.endswith("execution_log.md"):
                return seed_log
            if name.endswith("TURN.md"):
                return seed_turn
            if name.endswith("STATE.md"):
                return seed_state
            return ""

        monkeypatch.setattr(agent_controller, "read_file", fake_read)

        errors = validate_state_files()

        assert all(not items for items in errors.values()), errors


class TestDetermineNextAction:
    """Test determine_next_action analyzes state and returns action."""

    def test_determine_next_action_returns_dict(self):
        """determine_next_action returns proper action dict."""
        with (
            patch("agent_controller.read_file", return_value=""),
        ):
            action = determine_next_action(skip_gates=True)

        # Should return dict with role and action_type
        assert isinstance(action, dict)
        assert "role" in action


class TestShouldOverwriteTurn:
    """Test should_overwrite_turn determines if TURN.md needs reset."""

    def test_should_overwrite_turn_true_when_file_absent(self):
        """WOT-2026-023e: a missing TURN.md must be overwritten -> True.

        Was `assert isinstance(result, bool)`, which accepted True OR False and
        verified nothing. Now asserts the VALUE. Mutation: make
        should_overwrite_turn return False for a missing file -> this fails.
        """
        with patch.object(Path, "exists", return_value=False):
            result = should_overwrite_turn(Path("/fake/TURN.md"))

        assert result is True

    def test_should_overwrite_turn_false_when_file_present_and_clean(self):
        """The counterpart value: a present TURN.md with no UNKNOWN/
        MANUAL_INTERVENTION marker must NOT be overwritten -> False."""
        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(Path, "read_text", return_value="TURN: builder ready\n"),
        ):
            result = should_overwrite_turn(Path("/fake/TURN.md"))

        assert result is False


class TestUpdateLogStatus:
    """Test update_log_status modifies execution log."""

    def test_update_log_status_true_when_estado_line_present(self):
        """WOT-2026-023e: happy path. A log that HAS an `**Estado:**` line gets
        it rewritten and the function returns True.

        The old test used a fixture WITHOUT `**Estado:**`, so it actually
        exercised the FAILURE path (return False) while its name promised the
        happy path -- and `assert isinstance(result, bool)` masked the mismatch
        (same defect class as WOT-2026-023a). Now the fixture reaches the write
        branch and the assert checks the VALUE.

        Mutation: make the write branch return False -> this fails.
        """
        log_with_estado = "# Execution Log\n\n**Estado:** READY\n"
        with (
            patch("agent_controller.read_file", return_value=log_with_estado),
            patch("agent_controller.write_file") as mock_write,
        ):
            result = update_log_status("IN_PROGRESS", "test note")

        assert result is True
        # And it actually wrote the new status (the write branch really ran).
        mock_write.assert_called_once()
        written = mock_write.call_args[0][1]
        assert "**Estado:** IN_PROGRESS" in written
        assert "test note" in written

    def test_update_log_status_false_when_no_estado_line(self):
        """The counterpart value: a log without an `**Estado:**` line cannot be
        updated -> False, and nothing is written."""
        with (
            patch("agent_controller.read_file", return_value="# Execution Log\n"),
            patch("agent_controller.write_file") as mock_write,
        ):
            result = update_log_status("IN_PROGRESS", "test note")

        assert result is False
        mock_write.assert_not_called()


class TestRunQualityGates:
    """Test run_quality_gates executes validation checks."""

    def test_run_quality_gates_returns_dict(self):
        """run_quality_gates returns result dict with expected keys."""
        with (
            patch("agent_controller.read_file", return_value=""),
            patch("agent_controller.subprocess"),
        ):
            result = run_quality_gates()

        assert isinstance(result, dict)
        # Should have standard result keys: errors, passed, summary, warnings
        assert "passed" in result
        assert "summary" in result

    def test_run_quality_gates_does_not_rerun_pytest_with_timeout(self):
        """WOT-2026-016c (iterado): el gate NO re-corre pytest con timeout=120.
        Delega en el stamp de run_pytest_safe. Un subprocess de pytest con
        timeout=120 sobre la suite canonica (>120s) volveria a los bugs
        (AUTO-REJECT espurio o no-op/falso-verde). Verifica que el gate no invoca
        pytest via subprocess.run."""
        mock_run = MagicMock(
            return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")
        )
        with (
            patch("agent_controller.read_file", return_value=""),
            patch("agent_controller.subprocess.run", mock_run),
            patch(
                "agent_controller._read_pytest_safe_verdict",
                return_value={"verdict": "green", "detail": "x"},
            ),
        ):
            run_quality_gates()

        pytest_calls = [
            call
            for call in mock_run.call_args_list
            if call.args and "pytest" in call.args[0]
        ]
        assert pytest_calls == [], (
            f"El gate NO debe re-correr pytest via subprocess; se encontro: {pytest_calls}"
        )

    def test_run_quality_gates_pytest_green_from_stamp(self):
        """WOT-2026-016c: stamp verde (run_pytest_safe) -> passed=True, [OK]."""
        with (
            patch("agent_controller.read_file", return_value=""),
            patch(
                "agent_controller.subprocess.run",
                MagicMock(return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")),
            ),
            patch(
                "agent_controller._read_pytest_safe_verdict",
                return_value={"verdict": "green", "detail": "suite verde"},
            ),
        ):
            result = run_quality_gates()
        assert result["passed"] is True
        assert any("[OK] Pytest" in msg for msg in result["summary"])

    def test_run_quality_gates_real_failure_is_not_masked(self):
        """WOT-2026-016c (el fix de fondo, contra Review 2): un fallo REAL de la
        suite NO se enmascara como pass. verdict=red -> passed=False. Esto cierra
        la ventana de falso-verde donde un test que falla en una suite lenta
        quedaba oculto como 'timeout benigno'."""
        with (
            patch("agent_controller.read_file", return_value=""),
            patch(
                "agent_controller.subprocess.run",
                MagicMock(return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")),
            ),
            patch(
                "agent_controller._read_pytest_safe_verdict",
                return_value={
                    "verdict": "red",
                    "detail": "1 test(s) fallando: ['tests/x.py::test_a']",
                },
            ),
        ):
            result = run_quality_gates()
        assert result["passed"] is False
        assert any("[FAIL] Pytest" in msg for msg in result["summary"])

    def test_run_quality_gates_inconclusive_stamp_does_not_fake_pass(self):
        """WOT-2026-016c: stamp ausente/desalineado -> WARN visible, NO fuerza
        pass silencioso ni fail. El pre-handoff canonico exige stamp fresco por
        separado; aqui es senal suave, no no-op."""
        with (
            patch("agent_controller.read_file", return_value=""),
            patch(
                "agent_controller.subprocess.run",
                MagicMock(return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")),
            ),
            patch(
                "agent_controller._read_pytest_safe_verdict",
                return_value={"verdict": "inconclusive", "detail": "sin last-run.json"},
            ),
        ):
            result = run_quality_gates()
        # No [OK] Pytest ni [FAIL] Pytest en summary; si un WARN accionable.
        assert not any("Pytest" in msg for msg in result["summary"])
        assert any(
            "no concluyente" in msg.lower() or "run_pytest_safe" in msg
            for msg in result["warnings"]
        )

    def test_run_quality_gates_inconclusive_stamp_prints_warning_to_operator(
        self, capsys
    ):
        """WOT-2026-016x: el WARN de stamp inconclusive debe llegar al operador
        como salida VISIBLE (stdout), no solo acumularse en result["warnings"].
        El veredicto NO cambia (passed sigue True); esto es puramente
        visibilidad diagnostica."""
        with (
            patch("agent_controller.read_file", return_value=""),
            patch(
                "agent_controller.subprocess.run",
                MagicMock(return_value=MagicMock(returncode=0, stdout=b"", stderr=b"")),
            ),
            patch(
                "agent_controller._read_pytest_safe_verdict",
                return_value={"verdict": "inconclusive", "detail": "sin last-run.json"},
            ),
        ):
            result = run_quality_gates()
        captured = capsys.readouterr()
        assert result["passed"] is True
        assert result["warnings"][0] in captured.out
        assert "no concluyente" in captured.out.lower()

    def test_read_pytest_safe_verdict_partial_coverage_is_inconclusive(
        self, tmp_path, monkeypatch
    ):
        """WOT-2026-016c (Rev2 nit): un stamp de cobertura PARCIAL (--level unit
        o paths explicitos) NO debe dar green, aunque exit_code sea 0 y el sha
        coincida con HEAD -- seria un falso verde con solo una fraccion de la
        suite. Debe degradar a inconclusive (mismo criterio que
        assert_canonical_suite_green: level==all + default_discovery)."""
        import agent_controller as ac

        # Repo git real con un commit, para que HEAD resuelva.
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=t@t",
                "-c",
                "user.name=t",
                "commit",
                "--allow-empty",
                "-q",
                "-m",
                "base",
            ],
            cwd=tmp_path,
            check=True,
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True
        ).stdout.strip()
        stamp_dir = tmp_path / ".agent" / "runtime" / "pytest-safe"
        stamp_dir.mkdir(parents=True)
        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)

        def write_stamp(**over):
            base = {
                "tested_commit_sha": head,
                "status": "finished",
                "exit_code": 0,
                "level": "all",
                "args_mode": "default_discovery",
            }
            base.update(over)
            (stamp_dir / "last-run.json").write_text(json.dumps(base), encoding="utf-8")

        # level=all + discovery + exit 0 -> green (control).
        write_stamp()
        assert ac._read_pytest_safe_verdict()["verdict"] == "green"
        # level=unit -> inconclusive aunque exit 0.
        write_stamp(level="unit")
        assert ac._read_pytest_safe_verdict()["verdict"] == "inconclusive"
        # paths explicitos -> inconclusive aunque exit 0.
        write_stamp(args_mode="explicit_paths")
        assert ac._read_pytest_safe_verdict()["verdict"] == "inconclusive"

    def test_read_pytest_safe_verdict_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch
    ):
        """WOT-2026-019b: un OSError al leer el stamp NO debe filtrar la ruta
        absoluta local (username incluido) en el detail devuelto. El except de
        OSError debe componer el detail via
        scope_gate._relativize_scope_path(exc.filename, PROJECT_ROOT), nunca
        str(exc) crudo ni exc.filename sin relativizar."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        stamp_dir = tmp_path / ".agent" / "runtime" / "pytest-safe"
        stamp_dir.mkdir(parents=True)
        stamp_path = stamp_dir / "last-run.json"
        # stamp_path.exists() debe ser True para llegar al try/except (linea
        # 2034-2035 corta antes con un detail distinto si no existe).
        stamp_path.write_text("{}", encoding="utf-8")

        absolute_path_str = str(stamp_path)
        real_read_text = Path.read_text

        def fake_read_text(self, *args, **kwargs):
            if self == stamp_path:
                raise OSError(13, "Permission denied", absolute_path_str)
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read_text)

        result = ac._read_pytest_safe_verdict()

        assert result["verdict"] == "inconclusive"
        detail = result["detail"]
        # La ruta absoluta simulada (que vive bajo tmp_path, con o sin
        # segmento de usuario real de esta maquina) no debe aparecer entera.
        assert absolute_path_str not in detail
        assert str(tmp_path) not in detail
        # El username real de quien ejecuta el test tampoco debe colarse.
        assert str(Path.home()) not in detail
        # Debe relativizar a <REPO_ROOT> (stamp_path esta dentro de PROJECT_ROOT).
        assert "<REPO_ROOT>" in detail
        assert "last-run.json" in detail
        # Informacion de diagnostico util (strerror/errno) se conserva.
        assert "Permission denied" in detail
        assert "13" in detail

    def test_read_pytest_safe_verdict_oserror_without_filename_is_safe(
        self, tmp_path, monkeypatch
    ):
        """WOT-2026-019b: si exc.filename es None (algunos OSError no lo
        traen), el except NO debe llamar a scope_gate._relativize_scope_path
        con None; debe caer al detail sin ruta (solo strerror/errno)."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        stamp_dir = tmp_path / ".agent" / "runtime" / "pytest-safe"
        stamp_dir.mkdir(parents=True)
        stamp_path = stamp_dir / "last-run.json"
        stamp_path.write_text("{}", encoding="utf-8")

        real_read_text = Path.read_text

        def fake_read_text(self, *args, **kwargs):
            if self == stamp_path:
                raise OSError("boom sin filename")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read_text)

        result = ac._read_pytest_safe_verdict()

        assert result["verdict"] == "inconclusive"
        assert str(tmp_path) not in result["detail"]

    def test_read_pytest_safe_verdict_jsondecodeerror_detail_unchanged(
        self, tmp_path, monkeypatch
    ):
        """WOT-2026-019b (paridad): json.JSONDecodeError sigue cayendo en su
        propia rama, con str(exc) intacto (describe linea/columna del JSON
        invalido, no una ruta de filesystem; no tiene el problema de PII que
        si tiene OSError, y no debe perder informacion de diagnostico)."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        stamp_dir = tmp_path / ".agent" / "runtime" / "pytest-safe"
        stamp_dir.mkdir(parents=True)
        (stamp_dir / "last-run.json").write_text(
            "{ esto no es json valido", encoding="utf-8"
        )

        result = ac._read_pytest_safe_verdict()

        assert result["verdict"] == "inconclusive"
        assert result["detail"].startswith("stamp ilegible: ")
        # str(exc) de JSONDecodeError describe posicion (linea/columna), no
        # una ruta de filesystem: no debe contener el path absoluto local.
        assert str(tmp_path) not in result["detail"]


class TestHumanGateThreshold:
    """WP-2026-106 B-fix: HUMAN_GATE threshold is a single source of truth."""

    def test_threshold_reads_from_agents_config(self, tmp_path, monkeypatch):
        """get_human_gate_threshold reads manager_review.max_attempts."""
        import json

        cfg = tmp_path / "agents.json"
        cfg.write_text(
            json.dumps({"manager_review": {"max_attempts": 5}}), encoding="utf-8"
        )
        monkeypatch.setattr(agent_controller, "AGENTS_CONFIG_PATH", cfg)
        assert agent_controller.get_human_gate_threshold() == 5

    def test_threshold_falls_back_when_config_missing(self, tmp_path, monkeypatch):
        """Missing config -> safe fallback, never the legacy hardcoded 3."""
        monkeypatch.setattr(
            agent_controller, "AGENTS_CONFIG_PATH", tmp_path / "absent.json"
        )
        result = agent_controller.get_human_gate_threshold()
        assert result == agent_controller.HUMAN_GATE_REJECTION_FALLBACK
        assert result != 3

    def test_threshold_falls_back_on_malformed_config(self, tmp_path, monkeypatch):
        """Malformed JSON -> fallback, no exception."""
        bad = tmp_path / "agents.json"
        bad.write_text("{not valid json", encoding="utf-8")
        monkeypatch.setattr(agent_controller, "AGENTS_CONFIG_PATH", bad)
        assert (
            agent_controller.get_human_gate_threshold()
            == agent_controller.HUMAN_GATE_REJECTION_FALLBACK
        )


class TestTicketProseIntegration:
    """WP-2026-162: Ticket prose validation integration in _handle_validate."""

    def test_validate_includes_ticket_prose_warnings(self, tmp_path, monkeypatch):
        """_handle_validate includes ticket_prose warnings when validator available."""
        # Mock validate_ticket_prose to return warnings
        mock_result = {
            "warnings": [
                {
                    "rule_id": "TP-PROSE-01",
                    "rule_name": "throat-clearing",
                    "evidence": "test",
                    "suggestion": "fix",
                }
            ],
            "warning_count": 1,
        }

        def mock_validate(work_plan_path, collab_dir):
            return mock_result

        # Patch WORK_PLAN and get_collab_dir
        fake_work_plan = tmp_path / "work_plan.md"
        fake_work_plan.write_text("# Plan\n", encoding="utf-8")
        fake_collab = tmp_path / "collab"
        fake_collab.mkdir()

        monkeypatch.setattr(agent_controller, "WORK_PLAN", fake_work_plan)
        monkeypatch.setattr(agent_controller, "get_collab_dir", lambda: fake_collab)

        # Mock the validate_state_files and other dependencies to return empty
        monkeypatch.setattr(agent_controller, "validate_state_files", lambda: {})
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda x: {}
        )
        monkeypatch.setattr(agent_controller, "read_file", lambda x: "")
        monkeypatch.setattr(agent_controller, "get_status", lambda x, y: "APPROVED")
        monkeypatch.setattr(
            agent_controller, "_check_scope_for_validate", lambda x, y: ([], [])
        )
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda x, y: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda x, y, z: {"errors": [], "warnings": []},
        )

        # Patch the import
        import sys

        mock_module = type(
            "MockModule",
            (),
            {"validate_ticket_prose": staticmethod(mock_validate)},
        )()
        monkeypatch.setitem(sys.modules, "scripts.validate_ticket_prose", mock_module)

        # Capture stdout
        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured

        try:
            exit_code = agent_controller._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        # Exit code should be 0 (warnings don't block)
        assert exit_code == 0
        output = captured.getvalue()
        assert "ticket_prose" in output or "TP-PROSE" in output

    def test_validate_seed_neutral_skips_ticket_specific_advisories(self, monkeypatch):
        """Seed neutral validation must stay green without prose/scope/bus checks."""
        seed_plan = (
            "# Work Plan - Seed\n\n"
            "## Metadata\n"
            "- **ID:** none\n"
            "- **Estado:** READY_TO_START\n"
            "- **deliverable_type:** code\n"
            "- **Titulo:** Seed neutral del motor\n"
            "- **Asignado a:** Manager\n"
        )
        seed_log = "# Execution Log - Seed\n\n**Estado:** READY_TO_START\n"
        seed_turn = (
            "# TURNO ACTUAL\n\n"
            "## Agente Activo\n\n"
            "| Campo | Valor |\n"
            "|-------|-------|\n"
            "| **ROL** | **MANAGER** |\n"
            "| **Plan ID** | none |\n"
            "| **Tipo** | SEED |\n"
            "| **Accion** | WAIT |\n"
        )
        seed_state = "ACTIVE_TICKET: none\nSTATUS: READY_TO_START\n"

        def fake_read(path):
            name = str(path)
            if name.endswith("work_plan.md"):
                return seed_plan
            if name.endswith("execution_log.md"):
                return seed_log
            if name.endswith("TURN.md"):
                return seed_turn
            if name.endswith("STATE.md"):
                return seed_state
            return ""

        monkeypatch.setattr(agent_controller, "read_file", fake_read)
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda _content: {}
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_scope_for_validate",
            lambda *_args: (_ for _ in ()).throw(
                AssertionError("scope check should be skipped for seed")
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_bus_drift",
            lambda *_args: (_ for _ in ()).throw(
                AssertionError("bus drift check should be skipped for seed")
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda *_args: (_ for _ in ()).throw(
                AssertionError("invariant check should be skipped for seed")
            ),
        )

        def fail_validate_ticket_prose(*_args, **_kwargs):
            raise AssertionError("ticket prose validator should be skipped for seed")

        mock_module = type(
            "MockModule",
            (),
            {"validate_ticket_prose": staticmethod(fail_validate_ticket_prose)},
        )()
        monkeypatch.setitem(sys.modules, "scripts.validate_ticket_prose", mock_module)

        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = agent_controller._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        assert exit_code == 0
        output = captured.getvalue()
        assert '"warnings": {}' in output

    def test_validate_seed_neutral_generalizes_beyond_motor_none_sentinel_047z(
        self, monkeypatch
    ):
        """A ``-`` seed ID skips every ticket-specific validation advisory."""
        seed_plan = (
            "# Work Plan - Seed\n\n"
            "## Metadata\n"
            "- **ID:** -\n"
            "- **Estado:** READY_TO_START\n"
            "- **deliverable_type:** code\n"
            "- **Titulo:** Seed neutral del motor\n"
            "- **Asignado a:** Manager\n"
        )
        seed_log = "# Execution Log - Seed\n\n**Estado:** READY_TO_START\n"

        def fake_read(path):
            name = str(path)
            if name.endswith("work_plan.md"):
                return seed_plan
            if name.endswith("execution_log.md"):
                return seed_log
            if name.endswith("STATE.md"):
                return "ACTIVE_TICKET: -\nSTATUS: READY_TO_START\n"
            return ""

        monkeypatch.setattr(agent_controller, "read_file", fake_read)
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda _content: {}
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_scope_for_validate",
            lambda *_args: (_ for _ in ()).throw(
                AssertionError("scope check should be skipped for seed")
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_bus_drift",
            lambda *_args: (_ for _ in ()).throw(
                AssertionError("bus drift check should be skipped for seed")
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda *_args: (_ for _ in ()).throw(
                AssertionError("invariant check should be skipped for seed")
            ),
        )

        def fail_validate_ticket_prose(*_args, **_kwargs):
            raise AssertionError("ticket prose validator should be skipped for seed")

        mock_module = type(
            "MockModule",
            (),
            {"validate_ticket_prose": staticmethod(fail_validate_ticket_prose)},
        )()
        monkeypatch.setitem(sys.modules, "scripts.validate_ticket_prose", mock_module)

        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = agent_controller._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        assert exit_code == 0
        output = captured.getvalue()
        assert '"warnings": {}' in output

    def test_validate_invalid_id_with_blocked_log_runs_ticket_checks_047z(
        self, tmp_path, monkeypatch
    ):
        """A non-ready log must not take the neutral-seed validation shortcut."""
        plan_content = (
            "# Work Plan - Seed\n\n"
            "## Metadata\n"
            "- **ID:** -\n"
            "- **Estado:** READY_TO_START\n"
            "- **deliverable_type:** code\n"
            "- **Titulo:** Seed con log no neutral\n"
            "- **Asignado a:** Manager\n"
        )
        log_content = "# Execution Log - Seed\n\n**Estado:** BLOCKED\n"
        calls = {"scope": 0}

        def fake_read(path):
            name = str(path)
            if name.endswith("work_plan.md"):
                return plan_content
            if name.endswith("execution_log.md"):
                return log_content
            if name.endswith("STATE.md"):
                return "ACTIVE_TICKET: -\nSTATUS: READY_TO_START\n"
            return ""

        monkeypatch.setattr(agent_controller, "read_file", fake_read)
        monkeypatch.setattr(agent_controller, "validate_state_files", lambda: {})
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda _content: {}
        )
        monkeypatch.setattr(agent_controller, "get_collab_dir", lambda: tmp_path)

        def record_scope(*_args):
            calls["scope"] += 1
            return [], []

        monkeypatch.setattr(agent_controller, "_check_scope_for_validate", record_scope)
        monkeypatch.setattr(
            agent_controller, "_check_bootstrap_mismatch", lambda *_args: []
        )
        monkeypatch.setattr(agent_controller, "_check_turn_supervisor_sync", lambda: [])
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda *_args: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda *_args: {"errors": [], "warnings": []},
        )
        monkeypatch.setattr(
            agent_controller,
            "_validate_contract_gap_coherence",
            lambda *_args: ([], []),
        )
        prose_module = type(
            "MockModule",
            (),
            {"validate_ticket_prose": staticmethod(lambda *_args: {"warnings": []})},
        )()
        monkeypatch.setitem(sys.modules, "scripts.validate_ticket_prose", prose_module)

        exit_code = agent_controller._handle_validate(json_output=True, no_heal=True)

        assert exit_code == 0
        assert calls == {"scope": 1}

    def test_seed_neutral_requires_ready_plan_when_log_is_ready_047z(self):
        """A blocked plan must not be neutral when the log is ready."""
        plan_content = (
            "# Work Plan - Seed\n\n## Metadata\n- **ID:** -\n- **Estado:** BLOCKED\n"
        )
        log_content = "# Execution Log - Seed\n\n**Estado:** READY_TO_START\n"

        assert not agent_controller.state_validation.is_seed_neutral_state(
            plan_content, log_content
        )

    def test_validate_graceful_degrade_without_validator(self, tmp_path, monkeypatch):
        """_handle_validate works even if validator not available."""
        # Mock the validate_ticket_prose import to raise ImportError
        import sys
        from types import ModuleType

        # Create a mock module that raises ImportError when validate_ticket_prose is accessed
        def mock_validate(*args, **kwargs):
            raise ImportError("Validator not available")

        mock_module = ModuleType("scripts.validate_ticket_prose")
        mock_module.validate_ticket_prose = mock_validate
        monkeypatch.setitem(sys.modules, "scripts.validate_ticket_prose", mock_module)

        # Mock file reads
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: "# Plan\n\n## Metadata\n- **ID:** TEST\n- **Estado:** APPROVED\n",
        )
        monkeypatch.setattr(agent_controller, "validate_state_files", lambda: {})
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda x: {}
        )
        monkeypatch.setattr(agent_controller, "get_status", lambda x, y: "APPROVED")
        monkeypatch.setattr(
            agent_controller, "_check_scope_for_validate", lambda x, y: ([], [])
        )
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda x, y: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda x, y, z: {"errors": [], "warnings": []},
        )

        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured

        try:
            exit_code = agent_controller._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        # Should still work and return 0
        assert exit_code == 0

    def _setup_backlog_validate(self, tmp_path, monkeypatch, reactivation_cell):
        """Wire _handle_validate with a real backlog whose ACTIVE ticket carries
        the given Reactivation cell. Returns (rc, parsed JSON output).

        WOT-2026-019f: the active ticket is WOT-2026-999z in completed-partial.
        """
        import sys
        from io import StringIO

        active_id = "WOT-2026-999z"
        collab = tmp_path / "collab"
        collab.mkdir()
        backlog = collab / "backlog.md"
        header = (
            "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de "
            "| Origen | Reactivation |\n"
            "|--|--|--|--|--|--|--|--|\n"
        )
        row = (
            f"| Media | {active_id} | titulo de prueba | motor/x "
            f"| completed-partial | - | session-test | {reactivation_cell} |\n"
        )
        backlog.write_text(
            "## Vista rapida\n\n" + header + row + "\n", encoding="utf-8"
        )

        plan_text = (
            f"# Plan\n\n## Metadata\n- **ID:** {active_id}\n- **Estado:** APPROVED\n"
        )
        monkeypatch.setattr(agent_controller, "read_file", lambda x: plan_text)
        monkeypatch.setattr(agent_controller, "get_collab_dir", lambda: collab)
        monkeypatch.setattr(agent_controller, "validate_state_files", lambda: {})
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda x: {}
        )
        monkeypatch.setattr(agent_controller, "get_status", lambda x, y: "APPROVED")
        monkeypatch.setattr(
            agent_controller, "_check_scope_for_validate", lambda x, y: ([], [])
        )
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda x, y: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda x, y, z: {"errors": [], "warnings": []},
        )
        prose_mod = type(
            "M",
            (),
            {"validate_ticket_prose": staticmethod(lambda *a, **k: {"warnings": []})},
        )()
        monkeypatch.setitem(sys.modules, "scripts.validate_ticket_prose", prose_mod)

        captured = StringIO()
        old = sys.stdout
        sys.stdout = captured
        try:
            rc = agent_controller._handle_validate(json_output=True)
        finally:
            sys.stdout = old
        return rc, json.loads(captured.getvalue())

    def test_validate_flags_free_prose_reactivation_early(self, tmp_path, monkeypatch):
        """WOT-2026-019f: a terminal ticket with a Reactivation in FREE PROSE must
        fail the per-ticket --validate, not only the closeout.

        Mutation: drop the backlog_reactivation branch from _handle_validate and
        this fails (the free-prose Reactivation would slip through to closeout).
        """
        rc, output = self._setup_backlog_validate(tmp_path, monkeypatch, "pendiente")
        assert rc != 0, "free-prose Reactivation on the active ticket must block early"
        errors_blob = json.dumps(output.get("errors", {}))
        assert "999z" in errors_blob or "Reactivation" in errors_blob

    def test_validate_accepts_structured_reactivation(self, tmp_path, monkeypatch):
        """The counterpart: a well-formed structured Reactivation does NOT block."""
        _rc, output = self._setup_backlog_validate(
            tmp_path, monkeypatch, "condition:algo-resuelto"
        )
        backlog_errs = json.dumps(output.get("errors", {}))
        assert "backlog_reactivation" not in backlog_errs, (
            "a structured Reactivation must not raise a backlog contract error"
        )


class TestSessionClose:
    """WP-2026-169: Test --session-close handler delegation and idempotency."""

    def test_session_close_already_completed(self, monkeypatch, tmp_path):
        """When STATE.md already COMPLETED and no --force, exit 0 silently.

        WOT-2026-042a: el fixture usaba el formato LEGACY ``Estado actual:``,
        que ya no existe en ningun STATE.md vivo (el formato vivo es
        ``ACTIVE_TICKET:``/``STATUS:``, ver el docstring de
        `_sync_state_after_session_close`; medido 2026-07-27: los unicos
        ``Estado actual:`` del arbol viven en backups de abril y mayo). Al
        acotar la idempotencia al CAMPO ``STATUS:``, este fixture irreal dejo
        de casar. Se actualiza al formato REAL en vez de relajar el guardia:
        un test verde contra un fixture que no espeja produccion no es senal
        (AGENTS.md, fixtures realistas).
        """
        monkeypatch.setattr(agent_controller, "STATE_FILE", tmp_path / "STATE.md")

        def mock_read(path):
            return "ACTIVE_TICKET: -\nSTATUS: COMPLETED\n"

        monkeypatch.setattr(agent_controller, "read_file", mock_read)

        code = agent_controller._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )
        assert code == 0

    def test_session_close_dry_run(self, monkeypatch, tmp_path):
        """--dry-run delegates and returns exit code without syncing state."""
        # Create mock scripts/session_closeout.py in temp dir
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)

        mock_run = MagicMock(
            return_value=MagicMock(returncode=0, stdout="[DRY-RUN] ok\n", stderr="")
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)

        def mock_read(path):
            return "Estado actual: IN_PROGRESS\n"

        monkeypatch.setattr(agent_controller, "read_file", mock_read)

        code = agent_controller._handle_session_close(
            dry_run=True,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )
        assert code == 0
        # Verify subprocess received --dry-run flag
        assert mock_run.called
        args = mock_run.call_args[0][0]
        assert "--dry-run" in args

    def test_session_close_uses_motor_script_for_external_motor_topology(
        self, monkeypatch, tmp_path
    ):
        """External-motor topology executes the motor-owned script with destination cwd."""
        motor_root = tmp_path / "motor"
        destination_root = tmp_path / "destination"
        script_dir = motor_root / "scripts"
        script_dir.mkdir(parents=True)
        destination_root.mkdir()
        script_path = script_dir / "session_closeout.py"
        script_path.write_text("", encoding="utf-8")

        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_root)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", destination_root)
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: "Estado actual: IN_PROGRESS\n",
        )
        mock_run = MagicMock(
            return_value=MagicMock(returncode=0, stdout="[DRY-RUN] ok\n", stderr="")
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)

        code = agent_controller._handle_session_close(
            dry_run=True,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=True,
            json_output=False,
        )

        assert code == 0
        assert mock_run.call_args[0][0][1] == str(script_path)
        assert mock_run.call_args.kwargs["cwd"] == destination_root

    def test_042a_completed_mentioned_in_prose_does_not_skip_the_closeout(
        self, monkeypatch, tmp_path
    ):
        """WOT-2026-042a: la idempotencia mira el CAMPO STATUS, no cualquier mencion.

        El guardia anterior era ``"COMPLETED" in state_content``: un substring
        CRUDO sobre STATE.md, que es una PROYECCION. Cualquier linea que
        NOMBRARA la palabra -- una nota de blocker, un titulo de ticket -- se
        leia como estado terminal y saltaba el closeout ENTERO devolviendo
        exit 0. Es el patron CEM de "un exit 0 puede significar no hice nada".

        Mutation: si el guardia vuelve al substring, este test cae porque el
        closeout NO se delega (mock_run.called es False).
        """
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)
        # Aisla el STATE.md real: el handler lo REESCRIBE al cerrar y sin esto
        # la corrida contamina el arbol (state leak medido 2026-07-27).
        monkeypatch.setattr(agent_controller, "STATE_FILE", tmp_path / "STATE.md")
        # Aisla .session_state.json real: _handle_session_close llama
        # save_session() en un close exitoso (WOT-2026-039d); sin este mock
        # escribe en .agent/collaboration/.session_state.json del repo real
        # (state leak medido 2026-10-16, suite --level all).
        monkeypatch.setattr(agent_controller, "save_session", lambda: None)

        mock_run = MagicMock(
            return_value=MagicMock(returncode=0, stdout="ok\n", stderr="")
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)

        # STATUS real = IN_PROGRESS. La palabra COMPLETED aparece en PROSA.
        def mock_read(path):
            return (
                "ACTIVE_TICKET: WOT-2026-999z\n"
                "STATUS: IN_PROGRESS\n"
                "BLOCKER: el guard de aterrizaje no marca COMPLETED al cerrar\n"
            )

        monkeypatch.setattr(agent_controller, "read_file", mock_read)

        code = agent_controller._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )

        assert code == 0
        assert mock_run.called, (
            "el closeout NO corrio: la palabra COMPLETED en prosa se leyo como "
            "estado terminal (regresion de WOT-2026-042a)"
        )

    @pytest.mark.parametrize(
        "terminal_status", ["SUPERSEDED", "BLOCKED_FINAL", "CLOSED", "completed"]
    )
    def test_042a_todos_los_terminales_del_bus_saltan_el_cierre(
        self, monkeypatch, tmp_path, terminal_status
    ):
        """WOT-2026-042a: la terminalidad la decide bus.state_machine, no un set local.

        Hallado por el review de Manager (BLOCKER): un
        ``frozenset({"COMPLETED"})`` propio seria un SEGUNDO oraculo de
        terminalidad. Y divergiria en un caso REAL: `bus/supervisor.py:956`
        escribe ``STATUS: {state.value}`` con CUALQUIER TicketState, asi que un
        ticket cerrado como SUPERSEDED o BLOCKED_FINAL -- terminales
        IRREVERSIBLES por diseno -- volveria a correr el closeout ENTERO.

        Cubre tambien el literal legacy ``CLOSED`` (que la autoridad reconoce
        sin promoverlo a TicketState) y una minuscula, porque
        `is_terminal_state` es case-insensitive en el VALOR.
        """
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(agent_controller, "STATE_FILE", tmp_path / "STATE.md")

        mock_run = MagicMock(
            return_value=MagicMock(returncode=0, stdout="ok\n", stderr="")
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: f"ACTIVE_TICKET: -\nSTATUS: {terminal_status}\n",
        )

        code = agent_controller._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )

        assert code == 0
        assert not mock_run.called, (
            f"el closeout CORRIO con STATUS: {terminal_status}, que la autoridad "
            "bus.state_machine declara terminal: hay un segundo oraculo de "
            "terminalidad divergente (regresion de WOT-2026-042a)"
        )

    def test_042a_status_field_completed_still_skips(self, monkeypatch, tmp_path):
        """WOT-2026-042a: la idempotencia LEGITIMA se conserva.

        Contrapartida del test anterior: cuando el CAMPO STATUS es terminal, el
        closeout sigue saltandose sin --force. El fix acota el guardia, no lo
        elimina.
        """
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)

        mock_run = MagicMock(
            return_value=MagicMock(returncode=0, stdout="ok\n", stderr="")
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)

        def mock_read(path):
            return "ACTIVE_TICKET: -\nSTATUS: COMPLETED\n"

        monkeypatch.setattr(agent_controller, "read_file", mock_read)

        code = agent_controller._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )

        assert code == 0
        assert not mock_run.called, (
            "el closeout corrio con STATUS: COMPLETED y sin --force: la "
            "idempotencia legitima se ha perdido"
        )

    def test_session_close_dry_run_passes_ticket(self, monkeypatch, tmp_path):
        """--session-close --dry-run --ticket WP-2026-168 passes the flag."""
        # Create mock scripts/session_closeout.py in temp dir
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)

        mock_run = MagicMock(
            return_value=MagicMock(returncode=0, stdout="[DRY-RUN] ok\n", stderr="")
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)

        def mock_read(path):
            return "Estado actual: IN_PROGRESS\n"

        monkeypatch.setattr(agent_controller, "read_file", mock_read)

        code = agent_controller._handle_session_close(
            dry_run=True,
            skip_slow=False,
            ticket="WP-2026-168",
            tickets=None,
            force_mode=False,
            json_output=False,
        )
        assert code == 0
        args = mock_run.call_args[0][0]
        assert "--ticket" in args
        assert "WP-2026-168" in args

    def test_session_close_real_syncs_state(self, monkeypatch, tmp_path):
        """Real close delegates and syncs STATE.md to COMPLETED."""
        # Create mock scripts/session_closeout.py in temp dir
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)

        written = {}

        def mock_write(path, content):
            written[str(path)] = content

        def mock_read(path):
            return "# State\nEstado actual: IN_PROGRESS\n"

        monkeypatch.setattr(agent_controller, "write_file", mock_write)
        monkeypatch.setattr(agent_controller, "read_file", mock_read)
        # Aisla .session_state.json real (ver docstring del fix hermano en
        # test_042a_completed_mentioned_in_prose_does_not_skip_the_closeout).
        monkeypatch.setattr(agent_controller, "save_session", lambda: None)

        mock_run = MagicMock(
            return_value=MagicMock(
                returncode=0, stdout="[OK] Session close completed\n", stderr=""
            )
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)

        code = agent_controller._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )
        assert code == 0
        # Verify STATE.md was synced to COMPLETED
        assert any("COMPLETED" in v for v in written.values())

    def test_session_close_force_overrides_idempotency(self, monkeypatch, tmp_path):
        """--force overrides already-completed guard and runs session close."""
        # Create mock scripts/session_closeout.py in temp dir
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)

        written = {}

        def mock_write(path, content):
            written[str(path)] = content

        def mock_read(path):
            return "Estado actual: COMPLETED\n"

        monkeypatch.setattr(agent_controller, "write_file", mock_write)
        monkeypatch.setattr(agent_controller, "read_file", mock_read)
        # Aisla .session_state.json real (ver docstring del fix hermano en
        # test_042a_completed_mentioned_in_prose_does_not_skip_the_closeout).
        monkeypatch.setattr(agent_controller, "save_session", lambda: None)

        mock_run = MagicMock(
            return_value=MagicMock(
                returncode=0, stdout="[OK] Session close completed\n", stderr=""
            )
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)

        code = agent_controller._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=True,
            json_output=False,
        )
        assert code == 0
        assert mock_run.called

    def test_session_close_script_not_found(self, monkeypatch):
        """When session_closeout.py is missing, exit with error."""
        nonexistent_root = Path("/nonexistent")
        monkeypatch.setattr(
            agent_controller,
            "PROJECT_ROOT",
            nonexistent_root,
        )
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", nonexistent_root)

        def mock_read(path):
            return "Estado actual: IN_PROGRESS\n"

        monkeypatch.setattr(agent_controller, "read_file", mock_read)

        code = agent_controller._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )
        assert code == 1


class TestPreHandoff:
    """WP-2026-173: --pre-handoff helper to stage commit and checkpoint.

    Test suite covers at least five cases:
    - happy path: commit + tag + clean tree
    - idempotent: no changes + tag already aligned
    - tag-only: no changes but tag missing → create tag without commit
    - hook failure: pre-commit hook fails → stderr propagated
    - dirty tree: tree still dirty after ops → error
    """

    _PLAN_ID = "WP-2026-173"
    _PLAN_CONTENT = f"""# Work Plan

## Metadata
- **ID:** {_PLAN_ID}
- **Estado:** APPROVED

## Files Likely Touched
- src/file1.py
- src/file2.py
"""

    @staticmethod
    def _make_git_mock(overrides=None):
        """Create a subprocess.run mock for git commands.

        Args:
            overrides: dict of pattern -> (returncode, stdout, stderr)
                       to override specific command responses.
        """
        default_overrides = {
            "git show HEAD:.opencode/opencode.json": (1, b"", b""),
            **(overrides or {}),
        }

        def mock_run(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)

            # Check overrides first
            for pattern, result in default_overrides.items():
                if pattern in cmd_str:
                    rc, out, err = result
                    return MagicMock(returncode=rc, stdout=out, stderr=err)

            # Default handlers
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="")
            if "rev-parse HEAD" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "add"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "commit"]:
                return MagicMock(
                    returncode=0, stdout="[main abc123] commit\n", stderr=""
                )
            if len(cmd) >= 3 and cmd[1] == "tag" and cmd[2] in ("-a", "-d"):
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "status"]:
                return MagicMock(returncode=0, stdout="", stderr="")

            return MagicMock(returncode=0, stdout="", stderr="")

        return mock_run

    def _setup_basic_mocks(self, monkeypatch, changed_files, whitelist_files):
        """Set up common mocks for pre_handoff tests.

        Args:
            monkeypatch: pytest monkeypatch fixture.
            changed_files: set of absolute paths for get_changed_files.
            whitelist_files: set of absolute paths for parse_files_likely_touched.
        """
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: self._PLAN_CONTENT if "work_plan" in str(x).lower() else "",
        )
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x: whitelist_files,
        )
        monkeypatch.setattr(
            agent_controller,
            "get_changed_files",
            lambda: changed_files,
        )
        # motor_checkpoint.assert_work_plan_committed calls
        # scope_gate.get_changed_files directly (not agent_controller's
        # wrapper), and scope_gate.get_changed_files's run_fn=subprocess.run
        # default is bound at import time, so patching agent_controller.subprocess
        # or agent_controller.get_changed_files above does not reach it. Patch
        # the module-level seam directly so pre-handoff never shells out to
        # real git for the work_plan.md commit check (see
        # tests/unit/test_motor_checkpoint.py::test_delegates_to_scope_gate_not_new_git_parser
        # for the canonical precedent of this pattern).
        monkeypatch.setattr(
            motor_checkpoint.scope_gate,
            "get_changed_files",
            lambda *, project_root, motor_root, run_fn=None: changed_files,
        )
        # Ensure .git exists for pre_handoff git directory check
        project_root = agent_controller.PROJECT_ROOT.resolve()
        git_path = project_root / ".git"
        original_exists = Path.exists

        def _patched_exists(self_path):
            if str(self_path) == str(git_path):
                return True
            return original_exists(self_path)

        monkeypatch.setattr(Path, "exists", _patched_exists)

    def _capture_output(self, func):
        """Run func capturing stdout+stderr, return (exit_code, combined_text)."""
        from io import StringIO

        captured_out = StringIO()
        captured_err = StringIO()
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        sys.stdout = captured_out
        sys.stderr = captured_err
        try:
            code = func()
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        combined = captured_out.getvalue() + captured_err.getvalue()
        return code, combined

    def test_happy_path_commit_tag_clean(self, monkeypatch):
        """Happy path: commit + tag + clean tree → exit 0."""
        project_root = agent_controller.PROJECT_ROOT.resolve()
        file1 = str(project_root / "src" / "file1.py")
        file2 = str(project_root / "src" / "file2.py")
        whitelist = {file1, file2}

        self._setup_basic_mocks(monkeypatch, whitelist, whitelist)

        git_mock = self._make_git_mock()
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}. Output: {output}"
        assert "Pre-handoff complete" in output

    def test_happy_path_resets_circuit_breaker(self, monkeypatch, tmp_path):
        """Successful pre-handoff should clear an OPEN circuit breaker."""
        project_root = agent_controller.PROJECT_ROOT.resolve()
        file1 = str(project_root / "src" / "file1.py")
        file2 = str(project_root / "src" / "file2.py")
        whitelist = {file1, file2}

        self._setup_basic_mocks(monkeypatch, whitelist, whitelist)

        git_mock = self._make_git_mock()
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        breaker_path = tmp_path / "runtime" / "circuit_breaker.json"
        breaker_path.parent.mkdir(parents=True, exist_ok=True)
        breaker_path.write_text(
            json.dumps(
                {
                    "state": "OPEN",
                    "failures": 4,
                    "no_progress_count": 2,
                    "reason": "previous handoff block",
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr(agent_controller, "CIRCUIT_BREAKER_PATH", breaker_path)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}. Output: {output}"
        breaker = agent_controller._read_circuit_breaker()
        assert breaker["state"] == "CLOSED"
        assert breaker["failures"] == 0
        assert breaker["no_progress_count"] == 0

    def test_idempotent_no_changes_tag_aligned(self, monkeypatch):
        """No changes + tag aligned → idempotent exit 0."""
        self._setup_basic_mocks(monkeypatch, set(), set())

        # Override: tag exists and aligns with HEAD
        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            if "rev-parse HEAD" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}. Output: {output}"
        assert "already aligned" in output

    def test_idempotent_reports_scope_discrepancy(self, monkeypatch):
        """WOT-2026-059z: idempotent path checks FLT scope against HEAD commit.

        Mutation: removing the scope check branch from the idempotent path
        means a file committed outside FLT slips through undetected.
        """
        project_root = agent_controller.PROJECT_ROOT.resolve()
        whitelisted = str(project_root / "src" / "file1.py")
        unlisted_file = "src/file_outside_flt.py"

        # FLT only contains file1.py (whitelisted)
        self._setup_basic_mocks(monkeypatch, set(), {whitelisted})

        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            if "rev-parse HEAD" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            # diff-tree: the committed HEAD contains file1.py (in FLT) and
            # file_outside_flt.py (NOT in FLT, should be reported).
            if "diff-tree" in cmd_str:
                return MagicMock(
                    returncode=0,
                    stdout=f"src/file1.py\n{unlisted_file}\n",
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}. Output: {output}"
        assert "already aligned" in output
        assert "Scope discrepancy" in output
        assert unlisted_file in output

    def test_idempotent_json_reports_scope_discrepancy(self, monkeypatch, capsys):
        """WOT-2026-059z: json_output mode includes scope_discrepancy in payload.

        Mutation: without the JSON scope_discrepancy field, consumers that
        parse the JSON output won't see the discrepancy.
        """
        project_root = agent_controller.PROJECT_ROOT.resolve()
        whitelisted = str(project_root / "src" / "file1.py")
        unlisted_file = "src/file_outside_flt.py"

        self._setup_basic_mocks(monkeypatch, set(), {whitelisted})

        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            if "rev-parse HEAD" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            if "diff-tree" in cmd_str:
                return MagicMock(
                    returncode=0,
                    stdout=f"src/file1.py\n{unlisted_file}\n",
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code = agent_controller._handle_pre_handoff(json_output=True)
        captured = capsys.readouterr()

        assert code == 0
        assert "scope_discrepancy" in captured.out
        assert unlisted_file in captured.out

    def test_no_changes_tag_missing_create_only(self, monkeypatch):
        """No changes + tag missing → create tag without commit."""
        self._setup_basic_mocks(monkeypatch, set(), set())

        tag_created = [False]

        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[1] == "tag" and cmd[2] == "-a":
                tag_created[0] = True
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "status"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            if "rev-parse HEAD" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}. Output: {output}"
        assert tag_created[0], "Tag was not created"
        assert "Created/refreshed tag" in output

    def test_no_changes_tag_misaligned_delete_then_recreate(self, monkeypatch):
        """No changes + existing misaligned tag → delete then recreate."""
        self._setup_basic_mocks(monkeypatch, set(), set())

        calls = []

        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            calls.append(cmd_str)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=0, stdout="oldsha\n", stderr="")
            if "rev-parse HEAD" in cmd_str:
                return MagicMock(returncode=0, stdout="newsha\n", stderr="")
            if len(cmd) >= 3 and cmd[:3] == ["git", "tag", "-d"]:
                return MagicMock(returncode=0, stdout="Deleted tag\n", stderr="")
            if len(cmd) >= 3 and cmd[:3] == ["git", "tag", "-a"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "status"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}. Output: {output}"
        assert any("git tag -d checkpoint/review-WP-2026-173" in c for c in calls), (
            output
        )
        assert any("git tag -a checkpoint/review-WP-2026-173" in c for c in calls), (
            output
        )
        assert next(i for i, c in enumerate(calls) if "git tag -d" in c) < next(
            i for i, c in enumerate(calls) if "git tag -a" in c
        ), output
        assert "Created/refreshed tag" in output

    def test_hook_failure_propagates_stderr(self, monkeypatch):
        """Pre-commit hook failure → stderr propagated, exit != 0."""
        project_root = agent_controller.PROJECT_ROOT.resolve()
        file1 = str(project_root / "src" / "file1.py")
        whitelist = {file1}
        fake_stderr = (
            "pre-commit hook failed\nAborting commit due to pre-commit hook.\n"
        )

        self._setup_basic_mocks(monkeypatch, whitelist, whitelist)

        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "add"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "commit"]:
                return MagicMock(returncode=1, stdout="", stderr=fake_stderr)
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code != 0, f"Expected non-zero, got {code}. Output: {output}"
        assert "pre-commit hook failed" in output, f"Missing error in output: {output}"

    def test_dirty_tree_after_ops(self, monkeypatch):
        """Dirty tree after commit + tag → error exit 1."""
        project_root = agent_controller.PROJECT_ROOT.resolve()
        file1 = str(project_root / "src" / "file1.py")
        whitelist = {file1}

        self._setup_basic_mocks(monkeypatch, whitelist, whitelist)

        # Override status to report a dirty file
        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "add"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "commit"]:
                return MagicMock(
                    returncode=0, stdout="[main abc123] commit\n", stderr=""
                )
            if len(cmd) >= 3 and cmd[1] == "tag" and cmd[2] == "-a":
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "status"]:
                # Simulate an untracked non-live file
                return MagicMock(
                    returncode=0,
                    stdout="?? untracked_output.txt\n",
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code != 0, f"Expected non-zero, got {code}. Output: {output}"
        assert "Tree still dirty" in output

    def test_pre_handoff_blocks_stale_builder_round(self, monkeypatch):
        """A stale Builder shell must not create checkpoint or commit new work."""
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: self._PLAN_CONTENT if "work_plan" in str(x).lower() else "",
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (False, 3, "stale Builder round 3; active round is 4"),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        emit_mock = MagicMock()
        monkeypatch.setattr(agent_controller, "event_bus", MagicMock(emit=emit_mock))

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 1, f"Expected 1, got {code}. Output: {output}"
        assert "stale Builder shell" in output
        assert emit_mock.call_count == 1
        assert emit_mock.call_args.kwargs["event_type"] == "HANDOFF_BLOCKED"

    @pytest.mark.parametrize(
        ("event_dict", "active_round"),
        [
            (
                {
                    "event_type": "STATE_CHANGED",
                    "payload": {"to_state": "READY_FOR_REVIEW"},
                },
                4,
            ),
            (
                {
                    "event_type": "STATE_CHANGED",
                    "payload": {"to_state": "READY_TO_CLOSE"},
                },
                5,
            ),
            (
                {
                    "event_type": "REVIEW_DECISION",
                    "payload": {"decision": "inspect"},
                },
                3,
            ),
            (
                {
                    "event_type": "STATE_CHANGED",
                    "payload": {"to_state": "COMPLETED"},
                },
                2,
            ),
        ],
    )
    def test_pre_handoff_orphan_for_post_success_states(
        self, monkeypatch, event_dict, active_round
    ):
        """Stale Builder shell on post-success states must emit STALE_BUILDER_ORPHAN and exit 0."""
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: self._PLAN_CONTENT if "work_plan" in str(x).lower() else "",
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (
                False,
                active_round - 1,
                f"stale Builder round {active_round - 1}; active round is {active_round}",
            ),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        emit_mock = MagicMock()
        monkeypatch.setattr(agent_controller, "event_bus", MagicMock(emit=emit_mock))

        mock_event = MagicMock()
        mock_event.to_dict.return_value = event_dict
        agent_controller.event_bus.read_events.return_value = [mock_event]

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}. Output: {output}"
        orphan_events = [
            call
            for call in emit_mock.call_args_list
            if call.kwargs.get("event_type") == "STALE_BUILDER_ORPHAN"
        ]
        assert orphan_events, "post-success stale must emit STALE_BUILDER_ORPHAN"
        handoff_events = [
            call
            for call in emit_mock.call_args_list
            if call.kwargs.get("event_type") == "HANDOFF_BLOCKED"
        ]
        assert not handoff_events, "must NOT emit HANDOFF_BLOCKED for orphan"

    def test_pre_handoff_stays_blocking_when_bus_state_unknown(self, monkeypatch):
        """Unknown bus state must keep the original stale Builder block."""
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: self._PLAN_CONTENT if "work_plan" in str(x).lower() else "",
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (False, 1, "stale Builder round 1; active round is 2"),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        emit_mock = MagicMock()
        monkeypatch.setattr(agent_controller, "event_bus", MagicMock(emit=emit_mock))
        agent_controller.event_bus.read_events.return_value = []

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 1, f"Expected 1, got {code}. Output: {output}"
        handoff_events = [
            call
            for call in emit_mock.call_args_list
            if call.kwargs.get("event_type") == "HANDOFF_BLOCKED"
        ]
        assert handoff_events, "unknown bus state must keep HANDOFF_BLOCKED"
        orphan_events = [
            call
            for call in emit_mock.call_args_list
            if call.kwargs.get("event_type") == "STALE_BUILDER_ORPHAN"
        ]
        assert not orphan_events


# =============================================================================
# Tests WP-2026-176: Motor code-only guard
# =============================================================================


class TestMotorCodeOnlyGuard:
    """Tests for motor code-only guard blocking write operations."""

    def test_is_motor_code_only_true(self, monkeypatch):
        """is_motor_code_only returns True when no AGENT_PROJECT_ROOT and marker exists."""
        monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)

        from runtime.project_root import is_motor_code_only

        # The actual motor repo has agent_controller.py, so this should be True
        # when run from the motor repo and AGENT_PROJECT_ROOT is not set
        result = is_motor_code_only()
        # Note: In test context, this may be False if tests run with AGENT_PROJECT_ROOT
        # or if the test filesystem differs. The marker check is reliable.
        from runtime.project_root import resolve_project_root

        marker = resolve_project_root() / ".agent" / "agent_controller.py"
        expected = marker.exists()
        assert result == expected

    def test_is_motor_code_only_false_with_env(self, monkeypatch, tmp_path):
        """is_motor_code_only returns False when AGENT_PROJECT_ROOT points to an external workspace.

        Uses a real existing external path (tmp_path) because the guard is
        fail-closed for non-existent paths: a non-existent AGENT_PROJECT_ROOT
        returns True, not False.
        """
        monkeypatch.setenv("AGENT_PROJECT_ROOT", str(tmp_path))

        from runtime.project_root import is_motor_code_only

        result = is_motor_code_only()
        assert result is False

    def test_is_motor_code_only_true_when_env_points_to_motor(self, monkeypatch):
        """is_motor_code_only returns True when AGENT_PROJECT_ROOT points to the motor itself.

        Regression guard for the --project-root . from-motor contamination
        bug (WOT-2026-020d): before the fix, any non-empty AGENT_PROJECT_ROOT
        returned False, so --bootstrap-ticket/--mark-ready could write into
        the motor's own .agent/collaboration/ and commit per-ticket artifacts.
        """
        import runtime.project_root as project_root_module

        motor_root = Path(project_root_module.__file__).resolve().parent.parent
        monkeypatch.setenv("AGENT_PROJECT_ROOT", str(motor_root))

        from runtime.project_root import is_motor_code_only

        result = is_motor_code_only()
        assert result is True

    def test_is_motor_code_only_true_when_env_path_nonexistent(self, monkeypatch):
        """is_motor_code_only returns True (fail-closed) for a non-existent env path."""
        monkeypatch.setenv(
            "AGENT_PROJECT_ROOT",
            str(Path("/tmp/definitely_not_a_real_workspace_zzz").resolve()),
        )

        from runtime.project_root import is_motor_code_only

        result = is_motor_code_only()
        assert result is True

    def test_main_blocks_mutating_flags(self, monkeypatch):
        """Motor code-only guard blocks --mark-ready when no AGENT_PROJECT_ROOT."""
        monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
        monkeypatch.setattr(agent_controller, "is_motor_code_only", lambda: True)

        # Simulate argv with --mark-ready
        test_argv = ["agent_controller.py", "--mark-ready", "--json"]
        monkeypatch.setattr(sys, "argv", test_argv)

        ensure_mock = MagicMock(
            side_effect=AssertionError("_ensure_runtime_dirs called")
        )
        bus_mock = MagicMock(side_effect=AssertionError("_get_event_bus called"))
        monkeypatch.setattr(agent_controller, "_ensure_runtime_dirs", ensure_mock)
        monkeypatch.setattr(agent_controller, "_get_event_bus", bus_mock)

        exit_code = agent_controller.main()
        assert exit_code == 1
        ensure_mock.assert_not_called()
        bus_mock.assert_not_called()

    def test_main_allows_non_mutating_flags(self, monkeypatch):
        """Motor code-only guard allows --validate even without AGENT_PROJECT_ROOT."""
        monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
        monkeypatch.setattr(agent_controller, "is_motor_code_only", lambda: True)

        # Simulate argv with --validate (should not be blocked)
        test_argv = ["agent_controller.py", "--validate", "--json"]
        monkeypatch.setattr(sys, "argv", test_argv)

        # Patch _ensure_runtime_dirs and _get_event_bus to be safe
        monkeypatch.setattr(agent_controller, "_ensure_runtime_dirs", lambda: None)
        monkeypatch.setattr(agent_controller, "_get_event_bus", lambda: None)

        # We need to also patch the validate handler to return 0, since it reads
        # files from the real filesystem and will fail.
        # WOT-2026-024a: _handle_validate gained a `no_heal` kwarg; the mock must
        # accept it or main()'s call `_handle_validate(json_output, no_heal=...)` raises.
        monkeypatch.setattr(
            agent_controller, "_handle_validate", lambda json_output, no_heal=False: 0
        )

        exit_code = agent_controller.main()
        assert exit_code == 0

    def test_main_blocks_pre_handoff(self, monkeypatch):
        """Motor code-only guard blocks --pre-handoff without AGENT_PROJECT_ROOT."""
        monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
        monkeypatch.setattr(agent_controller, "is_motor_code_only", lambda: True)

        test_argv = ["agent_controller.py", "--pre-handoff"]
        monkeypatch.setattr(sys, "argv", test_argv)
        monkeypatch.setattr(agent_controller, "_ensure_runtime_dirs", lambda: None)
        monkeypatch.setattr(agent_controller, "_get_event_bus", lambda: None)

        exit_code = agent_controller.main()
        assert exit_code == 1

    def test_main_blocks_session_close(self, monkeypatch):
        """Motor code-only guard blocks --session-close without AGENT_PROJECT_ROOT."""
        monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
        monkeypatch.setattr(agent_controller, "is_motor_code_only", lambda: True)

        test_argv = ["agent_controller.py", "--session-close"]
        monkeypatch.setattr(sys, "argv", test_argv)
        monkeypatch.setattr(agent_controller, "_ensure_runtime_dirs", lambda: None)
        monkeypatch.setattr(agent_controller, "_get_event_bus", lambda: None)

        exit_code = agent_controller.main()
        assert exit_code == 1


# ======================================================================
# WT-2026-181: Dual WP-/WT- prefix regression tests
# ======================================================================


class TestDualPrefixParsing:
    """Verify parsers accept both WP- and WT- prefixes identically."""

    def test_get_plan_id_extracts_wp(self):
        """get_plan_id() extracts WP-2026-XXX correctly."""
        content = "# Work Plan\n- **ID:** WP-2026-100\n- **Estado:** APPROVED\n"
        assert agent_controller.get_plan_id(content) == "WP-2026-100"

    def test_get_plan_id_extracts_wt(self):
        """get_plan_id() extracts WT-2026-XXX correctly."""
        content = "# Work Plan\n- **ID:** WT-2026-100\n- **Estado:** APPROVED\n"
        assert agent_controller.get_plan_id(content) == "WT-2026-100"

    def test_get_plan_id_extracts_wp_from_plan_id_label(self):
        """get_plan_id() handles **Plan ID:** label with WP- prefix."""
        content = "# Work Plan\n- **Plan ID:** WP-2026-100\n"
        assert agent_controller.get_plan_id(content) == "WP-2026-100"

    def test_get_plan_id_extracts_wt_from_plan_id_label(self):
        """get_plan_id() handles **Plan ID:** label with WT- prefix."""
        content = "# Work Plan\n- **Plan ID:** WT-2026-100\n"
        assert agent_controller.get_plan_id(content) == "WT-2026-100"

    def test_get_plan_id_returns_na_for_missing(self):
        """get_plan_id() returns N/A when no ID is present."""
        content = "# Work Plan\n- **Estado:** PENDING\n"
        assert agent_controller.get_plan_id(content) == "N/A"

    def test_get_plan_id_ignores_backtick_quoted_marker_citation(self):
        """Quoted marker prose does not shadow a later real plan ID."""
        content = (
            "Documentation cites `**ID:**` in prose, not as a plan field.\n"
            "- **ID:** WP-2026-074y\n"
        )
        assert agent_controller.get_plan_id(content) == "WP-2026-074y"

    def test_get_plan_id_returns_na_when_only_cited_in_prose(self):
        """A marker cited only in prose is not a plan ID."""
        content = "Documentation cites `**Plan ID:**` in prose only.\n"
        assert agent_controller.get_plan_id(content) == "N/A"

    def test_validation_accepts_wp_ticket_in_work_plan(self, monkeypatch):
        """get_plan_id() extracts WP- from work_plan content and returns dict result."""
        wp_content = "# Work Plan\n- **ID:** WP-2026-100\n- **Estado:** APPROVED\n- **deliverable_type:** code\n"
        plan_id = agent_controller.get_plan_id(wp_content)
        assert plan_id == "WP-2026-100"

    def test_validation_accepts_wt_ticket_in_work_plan(self, monkeypatch):
        """get_plan_id() extracts WT- from work_plan content."""
        wp_content = "# Work Plan\n- **ID:** WT-2026-100\n- **Estado:** APPROVED\n- **deliverable_type:** code\n"
        plan_id = agent_controller.get_plan_id(wp_content)
        assert plan_id == "WT-2026-100"


# ======================================================================
# WT-2026-188: Closeout commit validation and state cleanup tests
# ======================================================================


class TestCloseoutCommitValidation:
    """WT-2026-188: Validate closeout commit message.

    Tests the pure _validate_closeout_commit_message() helper.
    """

    _ACTIVE_ID = "WT-2026-188"

    def test_manager_approve_accepts_checkpoint_commit_message_with_active_id(self):
        """A keyword is allowed when the active ticket is cited."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            "chore(WT-2026-188): pre-handoff checkpoint", self._ACTIVE_ID
        )
        assert valid, f"Expected valid, got: {reason}"

    def test_closeout_accepts_accredited_checkpoint_m3_subject(self):
        """The accredited M3 subject passes when it cites the active ticket."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            "WOT-2026-068q: el cierre acepta el commit acreditado por el checkpoint M3",
            "WOT-2026-068q",
        )
        assert (valid, reason) == (True, "")

    def test_closeout_rejects_accredited_subject_for_other_active_ticket(self):
        """The accredited subject is rejected when the active ticket differs."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            "WOT-2026-068q: el cierre acepta el commit acreditado por el checkpoint M3",
            "WOT-2026-099",
        )
        assert not valid
        assert "Commit references" in reason

    @pytest.mark.parametrize("keyword", ("checkpoint", "pre-handoff", "wip", "interim"))
    def test_closeout_rejects_each_generic_checkpoint_keyword(self, keyword):
        """Each strong generic signal remains identifiable without a ticket."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            f"maintenance: {keyword}", self._ACTIVE_ID
        )
        assert not valid
        assert "does not reference any ticket ID" in reason
        assert keyword in reason

    def test_manager_approve_rejects_checkpoint_without_ticket_with_strong_reason(self):
        """A generic keyword without a ticket remains blocked by the strong signal."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            "chore: pre-handoff checkpoint", self._ACTIVE_ID
        )
        assert not valid
        assert "does not reference any ticket ID" in reason
        assert any(keyword in reason for keyword in ("checkpoint", "pre-handoff"))

    def test_manager_approve_rejects_commit_message_with_wrong_ticket_id(self):
        """Message referencing a valid but different ticket ID is rejected."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            "feat(WT-2026-187): improve closeout validation", self._ACTIVE_ID
        )
        assert not valid, f"Expected invalid, got reason: {reason}"
        # Must detect that WT-2026-187 != WT-2026-188
        assert "WT-2026-187" in reason

    def test_manager_approve_rejects_commit_message_without_ticket_id(self):
        """Message without any ticket ID is rejected."""
        valid, _reason = agent_controller._validate_closeout_commit_message(
            "fix: minor cleanup", self._ACTIVE_ID
        )
        assert not valid

    def test_manager_approve_accepts_commit_message_with_active_ticket_id(self):
        """Message with correct ID and descriptive content is accepted."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            "feat(WT-2026-188): validate canonical closeout commit hygiene",
            self._ACTIVE_ID,
        )
        assert valid, f"Expected valid, got: {reason}"

    def test_manager_approve_accepts_canonical_closeout_message_with_active_ticket_id(
        self,
    ):
        """Canonical format 'TICKET-ID: msg' (no Conventional Commits) is accepted."""
        valid, reason = agent_controller._validate_closeout_commit_message(
            "WT-2026-188: canonical closeout", self._ACTIVE_ID
        )
        assert valid, f"Expected valid, got: {reason}"

    def test_manager_approve_accepts_commit_message_with_alphanumeric_suffix(self):
        """Canonical parser must preserve ticket suffixes like WT-2026-248a."""
        active_id = "WT-2026-248a"
        valid, reason = agent_controller._validate_closeout_commit_message(
            "fix(WT-2026-248a): preserve canonical suffix in manager approve",
            active_id,
        )
        assert valid, f"Expected valid suffix-preserving match, got: {reason}"


class TestManagerApproveStateCleanup:
    """WT-2026-188: --manager-approve clears auxiliary state files."""

    def test_manager_approve_clears_manager_bridge_state(self, tmp_path, monkeypatch):
        """manager_bridge_state.json is removed after closeout."""
        state_file = tmp_path / "manager_bridge_state.json"
        state_file.write_text('{"last_processed_sequence": 42}', encoding="utf-8")
        monkeypatch.setattr(agent_controller, "_MANAGER_BRIDGE_STATE_PATH", state_file)
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            tmp_path / "supervisor_state.json",
        )
        assert state_file.exists()
        agent_controller._clear_auxiliary_states("WT-2026-188")
        assert not state_file.exists()

    def test_manager_approve_clears_supervisor_state(self, tmp_path, monkeypatch):
        """supervisor_state.json is removed after closeout."""
        state_file = tmp_path / "supervisor_state.json"
        state_file.write_text('{"active_ticket": "WT-2026-188"}', encoding="utf-8")
        monkeypatch.setattr(agent_controller, "_SUPERVISOR_STATE_PATH", state_file)
        monkeypatch.setattr(
            agent_controller,
            "_MANAGER_BRIDGE_STATE_PATH",
            tmp_path / "manager_bridge_state.json",
        )
        assert state_file.exists()
        agent_controller._clear_auxiliary_states("WT-2026-188")
        assert not state_file.exists()

    def test_clear_does_not_fail_on_missing(self, tmp_path, monkeypatch):
        """Clearing non-existent state files is a no-op (no exception)."""
        monkeypatch.setattr(
            agent_controller,
            "_MANAGER_BRIDGE_STATE_PATH",
            tmp_path / "nonexistent_mgr.json",
        )
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            tmp_path / "nonexistent_sup.json",
        )
        # Should not raise even if files don't exist
        agent_controller._clear_auxiliary_states("WT-2026-188")

    def test_clear_removes_both_files(self, tmp_path, monkeypatch):
        """Both auxiliary state files are removed by a single call."""
        mgr = tmp_path / "manager_bridge_state.json"
        sup = tmp_path / "supervisor_state.json"
        mgr.write_text("{}", encoding="utf-8")
        sup.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(agent_controller, "_MANAGER_BRIDGE_STATE_PATH", mgr)
        monkeypatch.setattr(agent_controller, "_SUPERVISOR_STATE_PATH", sup)

        agent_controller._clear_auxiliary_states("WT-2026-188")

        assert not mgr.exists()
        assert not sup.exists()

    def test_closeout_updates_compact_state_projection(self, monkeypatch):
        """Compact ACTIVE_TICKET/STATUS projections close to COMPLETED."""
        written = {}

        def fake_read(path):
            if str(path).endswith("STATE.md"):
                return "ACTIVE_TICKET: WT-2026-208\nSTATUS: READY_FOR_REVIEW\n"
            return ""

        monkeypatch.setattr(agent_controller, "read_file", fake_read)
        monkeypatch.setattr(
            agent_controller,
            "write_file",
            lambda path, content: written.__setitem__(str(path), content),
        )
        monkeypatch.setattr(agent_controller, "update_log_status", lambda *_args: True)
        monkeypatch.setattr(agent_controller, "update_turn_file", lambda *_args: None)

        agent_controller._sync_markdowns_to_completed("WT-2026-208")

        state_content = next(
            content for path, content in written.items() if path.endswith("STATE.md")
        )
        assert "ACTIVE_TICKET: WT-2026-208" in state_content
        assert "STATUS: COMPLETED" in state_content


class TestWorkPlanArchiveOnRotation:
    """WOT-2026-067o: closeout archives the live work_plan before rotating it."""

    _PLAN_ID = "WOT-2026-900"
    _PLAN_TEMPLATE = (
        "# Plan de Trabajo: {plan_id}\n"
        "\n"
        "## Metadata\n"
        "- **ID:** {plan_id}\n"
        "- **Estado:** APPROVED\n"
        "- **deliverable_type:** code\n"
    )

    def _prepare_closeout(self, monkeypatch, tmp_path):
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        work_plan = collab / "work_plan.md"
        work_plan.write_text(
            self._PLAN_TEMPLATE.format(plan_id=self._PLAN_ID), encoding="utf-8"
        )
        exec_log = collab / "execution_log.md"
        exec_log.write_text("**Estado:** READY_FOR_REVIEW\n", encoding="utf-8")
        state = collab / "STATE.md"
        state.write_text("STATUS: READY_FOR_REVIEW\n", encoding="utf-8")
        turn = collab / "TURN.md"
        turn.write_text("# TURNO ACTUAL\n", encoding="utf-8")

        monkeypatch.setattr(agent_controller, "WORK_PLAN", work_plan)
        monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
        monkeypatch.setattr(agent_controller, "STATE_FILE", state)
        monkeypatch.setattr(agent_controller, "TURN_FILE", turn)
        monkeypatch.setattr(agent_controller, "update_log_status", lambda *_a: True)
        monkeypatch.setattr(agent_controller, "update_turn_file", lambda *_a: None)
        return collab, work_plan

    def test_archive_is_byte_identical_to_pre_rotation_plan(
        self, tmp_path, monkeypatch
    ):
        """The archived copy must match the live plan byte for byte."""
        collab, work_plan = self._prepare_closeout(monkeypatch, tmp_path)
        pre_sha = hashlib.sha256(work_plan.read_bytes()).hexdigest()

        agent_controller._sync_markdowns_to_completed(self._PLAN_ID)

        archived = collab / "_archive" / f"work_plan_{self._PLAN_ID}.md"
        assert archived.exists()
        assert hashlib.sha256(archived.read_bytes()).hexdigest() == pre_sha
        # The rotation still ran: the live plan now reads COMPLETED.
        assert "- **Estado:** COMPLETED" in work_plan.read_text(encoding="utf-8")

    def test_archive_name_uses_plan_id_not_entrant_ticket(self, tmp_path, monkeypatch):
        """The name derives from the plan ID being overwritten, not the ticket."""
        collab, _ = self._prepare_closeout(monkeypatch, tmp_path)
        other_ticket = "WOT-2026-999"

        agent_controller._sync_markdowns_to_completed(other_ticket)

        assert (collab / "_archive" / f"work_plan_{self._PLAN_ID}.md").exists()
        assert not (collab / "_archive" / f"work_plan_{other_ticket}.md").exists()

    def test_existing_archive_is_not_overwritten(self, tmp_path, monkeypatch):
        """A pre-existing copy is preserved and the rotation is not aborted."""
        collab, work_plan = self._prepare_closeout(monkeypatch, tmp_path)
        archive_dir = collab / "_archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        archived = archive_dir / f"work_plan_{self._PLAN_ID}.md"
        preexisting = "PREVIOUS ARCHIVE CONTENT\n"
        archived.write_text(preexisting, encoding="utf-8")
        pre_sha = hashlib.sha256(archived.read_bytes()).hexdigest()

        agent_controller._sync_markdowns_to_completed(self._PLAN_ID)

        assert hashlib.sha256(archived.read_bytes()).hexdigest() == pre_sha
        assert archived.read_text(encoding="utf-8") == preexisting
        # Rotation is not aborted by the collision.
        assert "- **Estado:** COMPLETED" in work_plan.read_text(encoding="utf-8")

    def test_missing_plan_id_skips_archive(self, tmp_path, monkeypatch):
        """No archive is written when get_plan_id returns the N/A sentinel."""
        collab, work_plan = self._prepare_closeout(monkeypatch, tmp_path)
        work_plan.write_text(
            "# Plan sin ID\n\n## Metadata\n- **Estado:** APPROVED\n",
            encoding="utf-8",
        )

        agent_controller._sync_markdowns_to_completed("WOT-2026-901")

        archive_dir = collab / "_archive"
        archived_files = (
            list(archive_dir.glob("work_plan_*.md")) if archive_dir.exists() else []
        )
        assert archived_files == []
        assert not (archive_dir / "work_plan_N/A.md").exists()
        # Rotation still ran.
        assert "- **Estado:** COMPLETED" in work_plan.read_text(encoding="utf-8")


# ======================================================================
# WT-2026-188: _handle_manager_approve integration tests
# These tests call _handle_manager_approve directly to prove the full flow,
# not just the isolated helpers.
# ======================================================================


class TestHandleManagerApproveIntegration:
    """WT-2026-188: _handle_manager_approve exercises full closeout flow.

    Proves that the handler:
    - Blocks on generic checkpoint commits
    - Blocks on wrong ticket ID in commit
    - Blocks on missing ticket ID in commit
    - Calls _clear_auxiliary_states on successful approve
    """

    _TICKET = "WT-2026-188"

    _WORK_PLAN = (
        "# Work Ticket - WT-2026-188\n"
        "## Metadata\n"
        "- **ID:** WT-2026-188\n"
        "- **Estado:** APPROVED\n"
        "- **deliverable_type:** code\n"
    )

    _EXEC_LOG_READY = "# Execution Log WT-2026-188\n\n**Estado:** READY_FOR_REVIEW\n"

    def _setup(self, monkeypatch, tmp_path, commit_msg: str):
        """Patch minimal scaffolding so _handle_manager_approve can run."""
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda p: (
                self._WORK_PLAN if "work_plan" in str(p) else self._EXEC_LOG_READY
            ),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        monkeypatch.setattr(agent_controller, "event_bus", None)
        monkeypatch.setattr(
            agent_controller, "_sync_markdowns_to_completed", lambda tid: None
        )
        monkeypatch.setattr(
            agent_controller, "_reset_circuit_breaker", lambda tid: None
        )
        monkeypatch.setattr(agent_controller, "_release_builder_lock", lambda tid: None)
        monkeypatch.setattr(
            agent_controller, "_emit_manager_approve_cascade", lambda bus, tid: None
        )
        # WOT-2026-079d: the canonical-suite gate at manager-approve is
        # exercised by its own focal suite (test_manager_approve.py). This
        # class predates that gate and does not construct a fresh-green
        # last-run.json, so patch it green to keep isolating the commit-gate
        # behavior these tests were written for.
        monkeypatch.setattr(
            agent_controller,
            "_enforce_canonical_suite_before_approval",
            lambda ticket_id, json_output: None,
        )
        # Patch commit check to return the supplied message
        monkeypatch.setattr(
            agent_controller,
            "_check_last_commit",
            lambda root, tid: agent_controller._validate_closeout_commit_message(
                commit_msg, tid
            ),
        )
        # Wire real state files into tmp_path
        mgr = tmp_path / "manager_bridge_state.json"
        sup = tmp_path / "supervisor_state.json"
        mgr.write_text('{"seq": 1}', encoding="utf-8")
        sup.write_text('{"active_ticket": "WT-2026-188"}', encoding="utf-8")
        monkeypatch.setattr(agent_controller, "_MANAGER_BRIDGE_STATE_PATH", mgr)
        monkeypatch.setattr(agent_controller, "_SUPERVISOR_STATE_PATH", sup)
        return mgr, sup

    def test_accepts_checkpoint_commit_that_cites_active_ticket(
        self, monkeypatch, tmp_path
    ):
        """_handle_manager_approve accepts a checkpoint citing the active ticket."""
        self._setup(monkeypatch, tmp_path, "chore(WT-2026-188): pre-handoff checkpoint")
        rc = agent_controller._handle_manager_approve(self._TICKET, False, False)
        assert rc == 0, "Expected closeout acceptance for the cited active ticket"

    def test_blocks_on_wrong_ticket_id_in_commit(self, monkeypatch, tmp_path):
        """_handle_manager_approve returns 1 when commit references a different ticket."""
        self._setup(
            monkeypatch, tmp_path, "feat(WT-2026-187): improve closeout validation"
        )
        rc = agent_controller._handle_manager_approve(self._TICKET, False, False)
        assert rc == 1, "Expected block on wrong ticket ID in commit"

    def test_force_only_bypasses_commit_validation(self, monkeypatch, tmp_path):
        """--force accepts an otherwise invalid commit message."""
        self._setup(monkeypatch, tmp_path, "chore: wip checkpoint")
        rc = agent_controller._handle_manager_approve(self._TICKET, False, True)
        assert rc == 0

    def test_blocks_on_missing_ticket_id_in_commit(self, monkeypatch, tmp_path):
        """_handle_manager_approve returns 1 when commit has no ticket ID."""
        self._setup(monkeypatch, tmp_path, "fix: minor cleanup")
        rc = agent_controller._handle_manager_approve(self._TICKET, False, False)
        assert rc == 1, "Expected block on commit without ticket ID"

    def test_clears_auxiliary_states_on_approve(self, monkeypatch, tmp_path):
        """_handle_manager_approve deletes both state files on successful close."""
        mgr, sup = self._setup(
            monkeypatch,
            tmp_path,
            "feat(WT-2026-188): validate canonical closeout commit hygiene",
        )
        assert mgr.exists() and sup.exists()
        rc = agent_controller._handle_manager_approve(self._TICKET, False, False)
        assert rc == 0, f"Expected success, got rc={rc}"
        assert not mgr.exists(), "manager_bridge_state.json must be deleted on approve"
        assert not sup.exists(), "supervisor_state.json must be deleted on approve"

    def test_historical_close_does_not_block_approval_after_reopen(
        self, monkeypatch, tmp_path
    ):
        """A reopened READY_FOR_REVIEW ticket must not return already_completed."""
        from bus.event_bus import EventBus

        self._setup(
            monkeypatch,
            tmp_path,
            "feat(WT-2026-188): validate canonical closeout commit hygiene",
        )
        bus = EventBus(runtime_dir=tmp_path / "events")
        bus.emit(
            "STATE_CHANGED",
            ticket_id=self._TICKET,
            actor="SUPERVISOR",
            payload={"from_state": "READY_TO_CLOSE", "to_state": "COMPLETED"},
        )
        bus.emit(
            "SUPERVISOR_CLOSED",
            ticket_id=self._TICKET,
            actor="SUPERVISOR",
            payload={"reason": "historical close"},
        )
        bus.emit(
            "STATE_CHANGED",
            ticket_id=self._TICKET,
            actor="SUPERVISOR",
            payload={"from_state": "COMPLETED", "to_state": "IN_PROGRESS"},
            allow_reentry=True,
        )
        bus.emit(
            "STATE_CHANGED",
            ticket_id=self._TICKET,
            actor="SUPERVISOR",
            payload={"from_state": "IN_PROGRESS", "to_state": "READY_FOR_REVIEW"},
        )

        cascade_calls = []
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        monkeypatch.setattr(agent_controller, "event_bus", bus)
        monkeypatch.setattr(
            agent_controller,
            "_emit_manager_approve_cascade",
            lambda active_bus, ticket_id: cascade_calls.append((active_bus, ticket_id)),
        )

        rc = agent_controller._handle_manager_approve(self._TICKET, False, True)

        assert rc == 0
        assert cascade_calls == [(bus, self._TICKET)]


class TestHandleManagerApproveDryRun:
    """WOT-2026-020h: --manager-approve --dry-run must be a no-op on state.

    Dry-run must NOT sync markdowns to COMPLETED, clear auxiliary states, nor
    emit the closeout cascade. It only reports what it would do.
    """

    _TICKET = "WT-2026-020h"

    _WORK_PLAN = (
        "# Work Ticket - WT-2026-020h\n"
        "## Metadata\n"
        "- **ID:** WT-2026-020h\n"
        "- **Estado:** APPROVED\n"
        "- **deliverable_type:** code\n"
    )

    _EXEC_LOG_READY = "# Execution Log WT-2026-020h\n\n**Estado:** READY_FOR_REVIEW\n"

    def _setup(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda p: (
                self._WORK_PLAN if "work_plan" in str(p) else self._EXEC_LOG_READY
            ),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        monkeypatch.setattr(agent_controller, "event_bus", None)
        calls = []
        monkeypatch.setattr(
            agent_controller,
            "_sync_markdowns_to_completed",
            lambda tid: calls.append("sync"),
        )
        monkeypatch.setattr(
            agent_controller,
            "_clear_auxiliary_states",
            lambda tid: calls.append("clear"),
        )
        monkeypatch.setattr(
            agent_controller,
            "_reset_circuit_breaker",
            lambda tid: calls.append("reset"),
        )
        monkeypatch.setattr(
            agent_controller,
            "_release_builder_lock",
            lambda tid: calls.append("release"),
        )
        monkeypatch.setattr(
            agent_controller,
            "_emit_manager_approve_cascade",
            lambda bus, tid: calls.append("cascade"),
        )
        # WOT-2026-079d: see TestHandleManagerApproveIntegration._setup for
        # why this class patches the suite gate green instead of the gate's
        # own focal coverage in test_manager_approve.py.
        monkeypatch.setattr(
            agent_controller,
            "_enforce_canonical_suite_before_approval",
            lambda ticket_id, json_output: None,
        )
        monkeypatch.setattr(
            agent_controller, "_check_last_commit", lambda root, tid: (True, "ok")
        )
        mgr = tmp_path / "manager_bridge_state.json"
        sup = tmp_path / "supervisor_state.json"
        mgr.write_text('{"seq": 1}', encoding="utf-8")
        sup.write_text('{"active_ticket": "WT-2026-020h"}', encoding="utf-8")
        monkeypatch.setattr(agent_controller, "_MANAGER_BRIDGE_STATE_PATH", mgr)
        monkeypatch.setattr(agent_controller, "_SUPERVISOR_STATE_PATH", sup)
        return calls, mgr, sup

    def test_dry_run_does_not_mutate_state(self, monkeypatch, tmp_path, capsys):
        """--dry-run leaves state unchanged: no sync, no clear, state files intact."""
        calls, mgr, sup = self._setup(monkeypatch, tmp_path)
        rc = agent_controller._handle_manager_approve(
            self._TICKET, False, False, dry_run=True
        )
        assert rc == 0
        assert calls == [], f"dry-run must not mutate state, got calls={calls}"
        assert mgr.exists() and sup.exists(), "dry-run must not delete state files"
        assert "DRY-RUN" in capsys.readouterr().out

    def test_real_run_still_applies_transition(self, monkeypatch, tmp_path):
        """Without --dry-run, the closeout still applies (regression guard)."""
        calls, _mgr, _sup = self._setup(monkeypatch, tmp_path)
        rc = agent_controller._handle_manager_approve(
            self._TICKET, False, False, dry_run=False
        )
        assert rc == 0
        assert "sync" in calls, "real run must sync markdowns to COMPLETED"
        assert "clear" in calls, "real run must clear auxiliary states"
        assert "reset" in calls, "real run must reset circuit breaker"
        assert "release" in calls, "real run must release builder lock"


class TestHandleReopenTerminalTicket:
    """WT-2026-233a: explicit reopen path for terminal tickets."""

    _TICKET = "WT-2026-208"
    _WORK_PLAN = (
        "# Work Ticket - WT-2026-208\n"
        "## Metadata\n"
        "- **ID:** WT-2026-208\n"
        "- **Estado:** APPROVED\n"
        "- **deliverable_type:** code\n"
    )
    _EXEC_LOG_COMPLETED = "# Execution Log WT-2026-208\n\n**Estado:** COMPLETED\n"

    class FakeEvent:
        def __init__(self, to_state):
            self.payload = {"from_state": "IN_PROGRESS", "to_state": to_state}

        def to_dict(self):
            return {
                "event_type": "STATE_CHANGED",
                "payload": self.payload,
            }

    class FakeBus:
        def __init__(self, to_state="COMPLETED"):
            self.emits = []
            self.to_state = to_state

        def read_events(self, ticket_id=None, event_type=None):
            return [TestHandleReopenTerminalTicket.FakeEvent(self.to_state)]

        def emit(self, *args, **kwargs):
            self.emits.append((args, kwargs))
            return object()

    def _setup(self, monkeypatch, *, active_ticket=None, bus_state="COMPLETED"):
        active_ticket = active_ticket or self._TICKET
        work_plan = self._WORK_PLAN.replace(self._TICKET, active_ticket)
        fake_bus = self.FakeBus(bus_state)
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda p: work_plan if "work_plan" in str(p) else self._EXEC_LOG_COMPLETED,
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        monkeypatch.setattr(agent_controller, "event_bus", fake_bus)
        monkeypatch.setattr(agent_controller, "update_log_status", lambda *_args: True)
        return fake_bus

    def test_reopens_completed_ticket_to_in_progress(self, monkeypatch):
        """The explicit reopen flag bypasses the terminal reentry guard intentionally."""
        fake_bus = self._setup(monkeypatch)
        sync_calls = []
        monkeypatch.setattr(
            "scripts.state_projection_sync.sync_state_projection",
            lambda **kwargs: sync_calls.append(kwargs) or True,
        )
        monkeypatch.setattr(
            agent_controller,
            "get_runtime_dir",
            lambda: Path("destination/.agent/runtime"),
        )
        monkeypatch.setattr(
            agent_controller,
            "get_collab_dir",
            lambda: Path("destination/.agent/collaboration"),
        )

        rc = agent_controller._handle_reopen_terminal_ticket(self._TICKET, False)

        assert rc == 0
        assert fake_bus.emits, "Expected reopen command to emit a state transition"
        _args, kwargs = fake_bus.emits[0]
        assert kwargs["ticket_id"] == self._TICKET
        assert kwargs["payload"]["to_state"] == "IN_PROGRESS"
        assert kwargs["allow_reentry"] is True
        assert sync_calls == [
            {
                "runtime_dir": Path("destination/.agent/runtime/events"),
                "collaboration_dir": Path("destination/.agent/collaboration"),
                "ticket_id": self._TICKET,
            }
        ]

    def test_rejects_ticket_mismatch(self, monkeypatch):
        """A terminal ticket cannot be reopened unless it is the active work plan."""
        fake_bus = self._setup(monkeypatch, active_ticket="WT-2026-999")

        rc = agent_controller._handle_reopen_terminal_ticket(self._TICKET, False)

        assert rc == 1
        assert fake_bus.emits == []

    def test_rejects_non_terminal_bus_state(self, monkeypatch):
        """The recovery command only accepts a bus-derived COMPLETED state."""
        fake_bus = self._setup(monkeypatch, bus_state="READY_FOR_REVIEW")

        rc = agent_controller._handle_reopen_terminal_ticket(self._TICKET, False)

        assert rc == 1
        assert fake_bus.emits == []


# ======================================================================
# WT-2026-188 Phase 4: Builder ready evidence gate tests
# ======================================================================


class TestImplementationEvidenceGate:
    """WP-2026-188 Phase 4: _check_implementation_evidence pure function tests.

    Tests the four required scenarios:
    - Rejects when only .agent/collaboration/ files changed
    - Rejects when execution_log.md has only boilerplate
    - Rejects when Files Likely Touched not in diff (best-effort)
    - Accepts when real file changed and log has evidence
    """

    _PLAN_ID = "WT-2026-188"
    # Minimal plan content with Files Likely Touched
    _PLAN_WITH_FILES = """# Work Plan

## Metadata
- **ID:** WT-2026-188
- **Estado:** APPROVED
- **deliverable_type:** code

## Files Likely Touched
- `src/module.py`
- `tests/test_module.py`
"""

    _PLAN_WITHOUT_FILES = """# Work Plan

## Metadata
- **ID:** WT-2026-188
- **Estado:** APPROVED
"""

    # Non-boilerplate execution log content (includes quality gate evidence for WT-2026-203)
    _LOG_WITH_EVIDENCE = """# Execution Log

**Estado:** IN_PROGRESS

- Implemented closeout commit validation
- Added `_check_implementation_evidence` function
- Ran quality gates: ruff, pytest
- All checks passed
"""

    # Boilerplate-only log
    _LOG_BOILERPLATE = """# Execution Log

**Estado:** IN_PROGRESS

Marked ready by Builder

Marked ready by Builder
"""

    @staticmethod
    def _make_git_mock(changed_files: list[str], plan_in_log: bool = True) -> MagicMock:
        """Create a subprocess.run mock that returns specific git diff output.

        Args:
            changed_files: list of file paths to return from git diff --name-only
            plan_in_log: if True, git log --oneline includes the plan_id
        """
        mock_stdout = "\n".join(changed_files)

        def mock_run(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
            if "diff --name-only" in cmd_str and "--cached" not in cmd_str:
                return MagicMock(returncode=0, stdout=mock_stdout, stderr="")
            if "diff --cached --name-only" in cmd_str:
                return MagicMock(returncode=0, stdout="", stderr="")
            if "log -1 --name-only" in cmd_str:
                return MagicMock(returncode=0, stdout="", stderr="")
            if "log --oneline" in cmd_str:
                if plan_in_log:
                    return MagicMock(
                        returncode=0,
                        stdout="7a3c596 WT-2026-188: some change\n",
                        stderr="",
                    )
                return MagicMock(
                    returncode=0, stdout="abc1234 other ticket\n", stderr=""
                )
            if "check-ignore" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        return MagicMock(side_effect=mock_run)

    def test_rejects_when_only_collaboration_files_changed(self, monkeypatch):
        """Evidence gate rejects when only .agent/collaboration/ files changed."""
        # Simulate git diff showing only collaboration files
        git_mock = self._make_git_mock(
            [
                ".agent/collaboration/execution_log.md",
                ".agent/collaboration/notifications.md",
            ]
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        # Mock work_plan and execution_log reads
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: (
                self._LOG_WITH_EVIDENCE
                if "execution_log.md" in str(x)
                else self._PLAN_WITHOUT_FILES
            ),
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        # Should reject: no implementation files outside collaboration
        assert any(
            "Collaboration-only" in err or "No implementation evidence" in err
            for err in errors
        ), f"Expected no-implementation-evidence error, got: {errors}"

    def test_rejects_when_execution_log_has_only_boilerplate(self, monkeypatch):
        """Evidence gate rejects when execution_log.md has only boilerplate."""
        # Simulate git diff showing a real file change
        git_mock = self._make_git_mock(
            [
                "src/module.py",
            ]
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        # Mock work_plan and execution_log reads - boilerplate log
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: (
                self._LOG_BOILERPLATE
                if "execution_log.md" in str(x)
                else self._PLAN_WITHOUT_FILES
            ),
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        # Should reject: log has only boilerplate
        assert any("boilerplate" in err.lower() for err in errors), (
            f"Expected boilerplate error, got: {errors}"
        )

    def test_rejects_when_files_likely_touched_not_in_diff(self, monkeypatch):
        """Evidence gate rejects (best-effort) when Files Likely Touched not in diff."""
        # Simulate git diff showing files NOT in Files Likely Touched
        git_mock = self._make_git_mock(
            [
                "unrelated/other.py",
            ]
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        # Mock reads: work_plan has Files Likely Touched section, log has evidence

        def mock_read(path):
            name = str(path).replace("\\", "/")
            if "execution_log.md" in name:
                return self._LOG_WITH_EVIDENCE
            if "work_plan.md" in name:
                return self._PLAN_WITH_FILES
            return ""

        monkeypatch.setattr(agent_controller, "read_file", mock_read)
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x: {
                "src/module.py",
                "tests/test_module.py",
            },
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        # Should produce Files Likely Touched mismatch error (best-effort)
        assert any("Files Likely Touched" in err for err in errors), (
            f"Expected Files Likely Touched error, got: {errors}"
        )

    def test_accepts_when_real_file_changed_and_log_has_evidence(self, monkeypatch):
        """Evidence gate accepts when real file changed and log has evidence."""
        # Simulate git diff showing a real implementation file
        git_mock = self._make_git_mock(
            [
                "src/module.py",
            ]
        )
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        # Mock reads: work_plan with files, log with evidence
        def mock_read(path):
            name = str(path).replace("\\", "/")
            if "execution_log.md" in name:
                return self._LOG_WITH_EVIDENCE
            if "work_plan.md" in name:
                return self._PLAN_WITH_FILES
            return ""

        monkeypatch.setattr(agent_controller, "read_file", mock_read)
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x: {
                "src/module.py",
                "tests/test_module.py",
            },
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        # All checks should pass
        assert errors == [], f"Expected no errors, got: {errors}"

    def test_gate_is_unconditional(self, monkeypatch):
        """Evidence gate is never bypassed: rejects even when no diff exists."""
        monkeypatch.setattr(agent_controller, "_collect_git_diff_files", lambda: [])
        monkeypatch.setattr(
            agent_controller, "_check_git_log_has_plan_id", lambda pid: False
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_log_has_quality_gate_evidence",
            lambda *_args, **_kwargs: False,
        )
        monkeypatch.setattr(agent_controller, "read_file", lambda name: "")
        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        assert errors, "Evidence gate must reject when there is no real implementation"

    # ===== WT-2026-203: New evidence gate tests =====

    def test_rejects_when_git_log_misses_plan_id(self, monkeypatch):
        """TP-01: --mark-ready blocks if git log --oneline -20 lacks plan_id."""
        # Simulate git diff showing real file change
        git_mock = self._make_git_mock(["src/module.py"], plan_in_log=False)
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        # Mock reads: log has quality gate evidence, plan exists
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: (
                self._LOG_WITH_EVIDENCE
                if "execution_log.md" in str(x)
                else self._PLAN_WITH_FILES
            ),
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        assert any("commit evidence" in err.lower() for err in errors), (
            f"Expected commit evidence error, got: {errors}"
        )

    def test_rejects_when_log_lacks_quality_gate_evidence(self, monkeypatch):
        """TP-02: --mark-ready blocks if execution_log.md lacks pytest/ruff/passed."""
        git_mock = self._make_git_mock(["src/module.py"], plan_in_log=True)
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        # Log without quality gate keywords but with non-boilerplate content
        # (passes the non-boilerplate check but fails the stricter quality gate check)
        log_no_qg = """# Execution Log

**Estado:** IN_PROGRESS

- Implemented the feature
- All tests were run manually
- Ready for review
"""

        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: (
                log_no_qg if "execution_log.md" in str(x) else self._PLAN_WITH_FILES
            ),
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        assert any("quality gate" in err.lower() for err in errors), (
            f"Expected quality gate evidence error, got: {errors}"
        )

    def test_accepts_when_all_new_checks_pass(self, monkeypatch):
        """All WT-2026-203 checks pass when git log has plan_id and log has QG evidence."""
        git_mock = self._make_git_mock(["src/module.py"], plan_in_log=True)
        monkeypatch.setattr(agent_controller.subprocess, "run", git_mock)

        def mock_read(path):
            name = str(path).replace("\\", "/")
            if "execution_log.md" in name:
                return self._LOG_WITH_EVIDENCE
            if "work_plan.md" in name:
                return self._PLAN_WITH_FILES
            return ""

        monkeypatch.setattr(agent_controller, "read_file", mock_read)
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x: {"src/module.py"},
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        assert errors == [], f"Expected no errors, got: {errors}"

    def test_flt_all_gitignored_true_when_all_gitignored(self, monkeypatch):
        """WOT-2026-019g: _flt_all_gitignored returns True when all FLT gitignored."""
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x, **kw: {"data/cache.json"},
        )

        def mock_run(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
            if "check-ignore" in cmd_str:
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)
        assert agent_controller._flt_all_gitignored("plan") is True

    def test_flt_all_gitignored_false_when_tracked(self, monkeypatch):
        """WOT-2026-019g: _flt_all_gitignored returns False when FLT is tracked."""
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x, **kw: {"src/module.py"},
        )

        def mock_run(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
            if "check-ignore" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(agent_controller.subprocess, "run", mock_run)
        assert agent_controller._flt_all_gitignored("plan") is False

    def test_code_ticket_gitignored_flt_skips_evidence_check(self, monkeypatch):
        """WOT-2026-019g: code ticket with gitignored FLT skips evidence checks."""
        git_mock = self._make_git_mock(
            [".agent/collaboration/execution_log.md"],
            plan_in_log=True,
        )
        original_side = git_mock.side_effect

        def extended_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
            if "check-ignore" in cmd_str:
                return MagicMock(returncode=0, stdout="", stderr="")
            return original_side(cmd, *args, **kwargs)

        monkeypatch.setattr(
            agent_controller.subprocess, "run", MagicMock(side_effect=extended_mock)
        )

        def mock_read(path):
            name = str(path).replace("\\", "/")
            if "execution_log.md" in name:
                return self._LOG_WITH_EVIDENCE
            if "work_plan.md" in name:
                return self._PLAN_WITH_FILES
            return ""

        monkeypatch.setattr(agent_controller, "read_file", mock_read)
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x, **kw: {"src/module.py", "tests/test_module.py"},
        )

        errors = agent_controller._check_implementation_evidence(self._PLAN_ID)
        assert not any("No implementation evidence" in err for err in errors), (
            f"Should skip for gitignored FLT, got: {errors}"
        )
        assert not any("Collaboration-only" in err for err in errors), (
            f"Should skip collab-only for gitignored FLT, got: {errors}"
        )
        assert not any("Files Likely Touched match" in err for err in errors), (
            f"Should skip FLT-match for gitignored FLT, got: {errors}"
        )


# =============================================================================
# Tests WT-2026-204: helpers de validacion de blockers y AUTO-REJECT
# =============================================================================


class TestValidateTurnBlockersContent:
    """WT-2026-204: _validate_turn_blockers_content helper."""

    def test_valid_non_empty_blockers(self):
        """Valid non-empty blockers return True."""
        assert (
            agent_controller._validate_turn_blockers_content(
                "- bus/parser.py: fix edge case"
            )
            is True
        )

    def test_empty_blockers_return_false(self):
        """Empty or whitespace-only blockers return False."""
        assert agent_controller._validate_turn_blockers_content("") is False
        assert agent_controller._validate_turn_blockers_content("   ") is False

    def test_oversized_blockers_return_false(self):
        """Blockers exceeding 15 KB return False."""
        big_blockers = "- file.py: " + "x" * (16 * 1024)
        assert agent_controller._validate_turn_blockers_content(big_blockers) is False

    def test_jsonl_crudo_blockers_return_false(self):
        """Blockers containing raw JSONL markers return False."""
        assert (
            agent_controller._validate_turn_blockers_content(
                '{"type":"text","part":{...}}'
            )
            is False
        )
        assert (
            agent_controller._validate_turn_blockers_content(
                "some text sessionID=abc123"
            )
            is False
        )


class TestAutoRejectQualityGates:
    """WT-2026-204: _check_quality_gates AUTO-REJECT path."""

    def test_auto_reject_has_distinct_instruction(self):
        """AUTO-REJECT produces distinct instruction without builder_rules refs."""
        with (
            patch(
                "agent_controller.run_quality_gates",
                return_value={
                    "passed": False,
                    "errors": [],
                    "summary": [],
                    "warnings": [],
                },
            ),
            patch("agent_controller.update_log_status"),
        ):
            result = agent_controller._check_quality_gates(
                plan_id="WT-2026-204",
                plan_type="IMPLEMENTATION",
                plan_status="APPROVED",
                skip_gates=False,
            )

        assert result is not None
        assert result["role"] == "BUILDER"
        # Must not reference old files
        assert result["context_file"] != ".builder_rules"
        assert result["workflow_file"] != ".agent/workflows/builder_workflow.md"
        # Must have distinct instruction
        assert "AUTO-REJECTED" in result["instruction"]
        assert result["instruction"] != (
            "RECHAZADO. Quality Gates fallaron. Corrige errores."
        )
        assert result["action_type"] == "FIX_QUALITY_ISSUES"

    def test_auto_reject_logs_auto_rejected_status(self):
        """AUTO-REJECT updates log status to AUTO-REJECTED."""
        logged_status = {}

        def fake_update_log_status(status, note):
            logged_status["status"] = status
            logged_status["note"] = note

        with (
            patch(
                "agent_controller.run_quality_gates",
                return_value={
                    "passed": False,
                    "errors": [],
                    "summary": [],
                    "warnings": [],
                },
            ),
            patch("agent_controller.update_log_status", fake_update_log_status),
        ):
            agent_controller._check_quality_gates(
                plan_id="WT-2026-204",
                plan_type="IMPLEMENTATION",
                plan_status="APPROVED",
                skip_gates=False,
            )

        assert logged_status.get("status") == "IN_PROGRESS"
        assert "AUTO-REJECTED" in logged_status.get("note", "")


class TestAgentControllerEvidence:
    """WT-2026-226a: Ensure agent_controller delegates correctly to bus.evidence."""

    def test_negative_no_commit_no_diff(self, tmp_path, monkeypatch):
        import agent_controller

        from tests.test_pre_handoff_guard import init_git_repo

        motor = tmp_path / "motor"
        dest = tmp_path / "dest"
        init_git_repo(motor)
        init_git_repo(dest)

        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
        # WOT-2026-018b: aislar del work_plan.md REAL. Sin este mock, el test lee el
        # deliverable_type del work_plan del repo; si es documentation/analysis/research,
        # _check_implementation_evidence retorna antes de emitir "No commit evidence"
        # (non_code_ticket -> early return) y el assert falla. El test hermano
        # test_semantic_parity_positive ya usa este mismo patron.
        monkeypatch.setattr(agent_controller, "read_file", lambda x: "")

        errors = agent_controller._check_implementation_evidence("WT-2026-999")

        assert any("No commit evidence" in err for err in errors)
        assert any("No implementation evidence" in err for err in errors)

    def test_semantic_parity_positive(self, tmp_path, monkeypatch):
        """agent_controller passes evidence gate when ticket commit exists."""
        import subprocess

        import agent_controller

        from tests.test_pre_handoff_guard import init_git_repo

        motor = tmp_path / "motor"
        init_git_repo(motor)

        (motor / "src").mkdir()
        (motor / "src" / "productive.py").write_text("print('test')")
        subprocess.run(["git", "add", "."], cwd=motor, check=True)
        subprocess.run(
            ["git", "commit", "-m", "WT-2026-999: add code"], cwd=motor, check=True
        )

        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", motor)

        # Mock out log checks
        monkeypatch.setattr(agent_controller, "_check_log_has_evidence", lambda: True)
        monkeypatch.setattr(
            agent_controller,
            "_check_log_has_quality_gate_evidence",
            lambda *_args, **_kwargs: True,
        )
        monkeypatch.setattr(agent_controller, "read_file", lambda x: "")

        errors = agent_controller._check_implementation_evidence("WT-2026-999")

        # None of the errors should be about missing implementation evidence or commits
        assert not any("No commit evidence" in err for err in errors)
        assert not any("No implementation evidence" in err for err in errors)
        assert not any("Collaboration-only" in err for err in errors)
        assert not any("Docs-only" in err for err in errors)

    def test_documentation_ticket_accepts_declared_deliverable_without_commit(
        self, tmp_path, monkeypatch
    ):
        """Documentation/research tickets should not require code commits."""
        import agent_controller

        report_path = tmp_path / ".agent" / "runtime" / "compare"
        report_path.mkdir(parents=True)
        report_file = report_path / "stablyai-orca-HEAD-2026-06-07.md"
        report_file.write_text("# report\n", encoding="utf-8")

        plan_content = f"""# Work Plan

- **deliverable_type:** research

## Deliverables
- `{report_file}`
"""
        log_content = """
# Execution Log

**Estado:** IN_PROGRESS

- Validate final tras reporte: exit code 0, 0 errores, 0 warnings
- Report persisted to runtime/compare
"""

        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                log_content if "execution_log.md" in str(path) else plan_content
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_check_log_has_evidence",
            lambda: True,
        )

        def fake_resolve_evidence(*_args, **_kwargs):
            return {
                "all_files": {str(report_file)},
                "has_ticket_commit": False,
                "is_collaboration_only": True,
                "is_docs_only": True,
                "has_productive_evidence": False,
            }

        from types import SimpleNamespace

        monkeypatch.setitem(
            sys.modules,
            "bus.evidence",
            SimpleNamespace(resolve_evidence=fake_resolve_evidence),
        )

        errors = agent_controller._check_implementation_evidence("WT-2026-236a")
        assert errors == [], (
            f"Expected no errors for research deliverable, got: {errors}"
        )

    def test_documentation_ticket_rejects_missing_declared_deliverable(
        self, tmp_path, monkeypatch
    ):
        """Documentation/research tickets still require declared artifacts."""
        import agent_controller

        report_file = (
            tmp_path
            / ".agent"
            / "runtime"
            / "compare"
            / "stablyai-orca-HEAD-2026-06-07.md"
        )
        plan_content = f"""# Work Plan

- **deliverable_type:** documentation

## Deliverables
- `{report_file}`
"""
        log_content = """
# Execution Log

**Estado:** IN_PROGRESS

- Validate final: exit code 0, 0 errors, 0 warnings
"""

        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                log_content if "execution_log.md" in str(path) else plan_content
            ),
        )
        monkeypatch.setattr(agent_controller, "_check_log_has_evidence", lambda: True)

        def fake_resolve_evidence(*_args, **_kwargs):
            return {
                "all_files": set(),
                "has_ticket_commit": False,
                "is_collaboration_only": False,
                "is_docs_only": False,
                "has_productive_evidence": False,
            }

        from types import SimpleNamespace

        monkeypatch.setitem(
            sys.modules,
            "bus.evidence",
            SimpleNamespace(resolve_evidence=fake_resolve_evidence),
        )

        errors = agent_controller._check_implementation_evidence("WT-2026-236a")
        assert any("Missing declared deliverables" in err for err in errors)

    def test_documentation_ticket_detects_missing_deliverable_under_subheader(
        self, tmp_path, monkeypatch
    ):
        """Files Likely Touched sub-sections must still declare artifacts."""
        import agent_controller

        report_file = (
            tmp_path
            / ".agent"
            / "runtime"
            / "compare"
            / "stablyai-orca-HEAD-2026-06-07.md"
        )
        plan_content = f"""# Work Plan

- **deliverable_type:** research

## Files Likely Touched

### repo_destino - Builder
- `{report_file}`
"""
        log_content = """
# Execution Log

**Estado:** IN_PROGRESS

- Validate final tras reporte: exit code 0, 0 errors, 0 warnings
"""

        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                log_content if "execution_log.md" in str(path) else plan_content
            ),
        )
        monkeypatch.setattr(agent_controller, "_check_log_has_evidence", lambda: True)

        from types import SimpleNamespace

        monkeypatch.setitem(
            sys.modules,
            "bus.evidence",
            SimpleNamespace(
                resolve_evidence=lambda *_args, **_kwargs: {
                    "all_files": set(),
                    "has_ticket_commit": False,
                    "is_collaboration_only": False,
                    "is_docs_only": False,
                    "has_productive_evidence": False,
                }
            ),
        )

        errors = agent_controller._check_implementation_evidence("WT-2026-236a")
        assert any("Missing declared deliverables" in err for err in errors)

    def test_documentation_deliverables_ignore_read_only_subheaders(
        self, tmp_path, monkeypatch
    ):
        """Read/inspect and Manager-only FLT paths are not required artifacts."""
        import agent_controller

        report_dir = tmp_path / ".agent" / "runtime" / "compare"
        report_dir.mkdir(parents=True)
        report_file = report_dir / "stablyai-orca-HEAD-2026-06-07.md"
        report_file.write_text("# report\n", encoding="utf-8")
        missing_read_only = tmp_path / "skills" / "repo-compare" / "SKILL.md"
        missing_manager_only = tmp_path / ".agent" / "collaboration" / "PLAN.md"

        plan_content = f"""# Work Plan

- **deliverable_type:** research

## Files Likely Touched

### repo_destino - Builder
- `{report_file}`

### repo_destino - Read/inspect only
- `{missing_read_only}`

### repo_destino - Manager only
- `{missing_manager_only}`
"""
        log_content = """
# Execution Log

**Estado:** IN_PROGRESS

- Reporte `.agent/runtime/compare/stablyai-orca-HEAD-2026-06-07.md` creado. Validate: exit code 0, 0 errors, 0 warnings.
"""

        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                log_content if "execution_log.md" in str(path) else plan_content
            ),
        )
        monkeypatch.setattr(agent_controller, "_check_log_has_evidence", lambda: True)

        from types import SimpleNamespace

        monkeypatch.setitem(
            sys.modules,
            "bus.evidence",
            SimpleNamespace(
                resolve_evidence=lambda *_args, **_kwargs: {
                    "all_files": {str(report_file)},
                    "has_ticket_commit": False,
                    "is_collaboration_only": True,
                    "is_docs_only": True,
                    "has_productive_evidence": False,
                }
            ),
        )

        errors = agent_controller._check_implementation_evidence("WT-2026-236a")
        assert errors == [], f"Read-only paths should not be required: {errors}"

    def test_documentation_quality_gate_ignores_planning_validate_entries(
        self, monkeypatch
    ):
        """Planning validate lines should not satisfy Builder deliverable evidence."""
        import agent_controller

        log_content = """
# Execution Log

**Estado:** IN_PROGRESS

- Validate final tras sustitucion de placeholders: exit code 0, 0 errors, 0 warnings.
- Fase 3: pendiente reporte `.agent/runtime/compare/stablyai-orca-HEAD-2026-06-07.md`.
"""

        monkeypatch.setattr(agent_controller, "read_file", lambda _path: log_content)

        assert (
            agent_controller._check_log_has_quality_gate_evidence("documentation")
            is False
        )

    def test_documentation_quality_gate_accepts_report_validate_entry(
        self, monkeypatch
    ):
        """Builder report evidence and validate result can close non-code tickets."""
        import agent_controller

        log_content = """
# Execution Log

**Estado:** IN_PROGRESS

- Validate final tras reporte `.agent/runtime/compare/stablyai-orca-HEAD-2026-06-07.md`: exit code 0, 0 errors, 0 warnings.
"""

        monkeypatch.setattr(agent_controller, "read_file", lambda _path: log_content)

        assert agent_controller._check_log_has_quality_gate_evidence("research") is True


# =============================================================================
# WT-2026-245b: external-motor checkpoint topology regression tests
# =============================================================================


class TestExternalMotorCheckpointTopology:
    """WT-2026-245b: Regression tests for checkpoint M3 in external-motor topology.

    In external-motor topology, the motor repo and workspace are separate directories.
    The checkpoint tag (checkpoint/review-<ticket>) must live in repo_motor,
    not in the workspace. These tests use real git repos in tmp_path to
    reproduce the bug: --pre-handoff creating the tag in the wrong root
    and --mark-ready failing to find it.

    [NON-REVERSE-CLASSICAL: regression test for identified bug - the fix
    was implemented first, then the test was written to prove it works.]
    """

    _PLAN_ID = "WT-2026-245b"
    _PLAN_CONTENT = f"""# Work Plan

## Metadata
- **ID:** {_PLAN_ID}
- **Estado:** APPROVED
- **deliverable_type:** code

## Files Likely Touched
- `.agent/agent_controller.py`
- `tests/test_agent_controller.py`
"""
    _DESTINO_PLAN_CONTENT = f"""# Work Plan

## Metadata
- **ID:** {_PLAN_ID}
- **Estado:** APPROVED
- **deliverable_type:** code
- **delivery_authority:** repo_destino

## Files Likely Touched
- `app.py`
"""

    @staticmethod
    def _init_git_repo(repo_path: Path) -> None:
        """Initialize a git repository with initial commit."""
        repo_path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=repo_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=repo_path,
            check=True,
            capture_output=True,
        )
        (repo_path / "README.md").write_text("# Test Repo")
        subprocess.run(
            ["git", "add", "."], cwd=repo_path, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "Initial commit"],
            cwd=repo_path,
            check=True,
            capture_output=True,
        )

    @staticmethod
    def _create_work_plan(workspace: Path) -> None:
        """Create work_plan.md in the workspace."""
        collab_dir = workspace / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        (collab_dir / "work_plan.md").write_text(
            TestExternalMotorCheckpointTopology._PLAN_CONTENT
        )

    @staticmethod
    def _create_execution_log(workspace: Path) -> None:
        """Create execution_log.md in the workspace."""
        collab_dir = workspace / ".agent" / "collaboration"
        collab_dir.mkdir(parents=True, exist_ok=True)
        (collab_dir / "execution_log.md").write_text(
            "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
        )

    def test_pre_handoff_creates_tag_in_motor_not_workspace(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """--pre-handoff in external-motor topology must create the tag in repo_motor, not workspace.

        Regression: if the workspace has its own .git, the old code would
        create the tag in the workspace (git_root = project_root). The fix
        delegates to _try_motor_tag() when motor_root != project_root.
        """
        # Setup: motor repo and workspace as separate directories
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)  # workspace also has .git in this topology
        self._create_work_plan(workspace)
        self._create_execution_log(workspace)
        # WOT-2026-009g: work_plan.md must be committed before handoff
        subprocess.run(
            [
                "git",
                "add",
                str(workspace / ".agent" / "collaboration" / "work_plan.md"),
            ],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "add work_plan"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )

        # Create a productive file in motor repo (simulating code changes)
        (motor_repo / "src").mkdir(parents=True, exist_ok=True)
        (motor_repo / "src" / "module.py").write_text("# productive change")
        subprocess.run(
            ["git", "add", "."], cwd=motor_repo, check=True, capture_output=True
        )

        # Monkey-patch the controller to use our temp repos
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)

        # Patch read_file to return our plan content
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                self._PLAN_CONTENT
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )

        # Patch _ensure_active_builder_round to pass
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )

        # Patch BUS_AVAILABLE to False to avoid bus dependency
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)

        # Patch motor_uncommitted_productive (imported from bus.evidence inside
        # _handle_pre_handoff) to return our file as an uncommitted motor change
        import bus.evidence

        monkeypatch.setattr(
            bus.evidence,
            "motor_uncommitted_productive",
            lambda root: {"src/module.py"},
        )

        # Patch parse_files_likely_touched to return our FLT paths
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda content: {
                str((motor_repo / ".agent" / "agent_controller.py").resolve()),
                str((motor_repo / "tests" / "test_agent_controller.py").resolve()),
            },
        )

        # Patch _parse_raw_flt_paths to return our FLT paths
        monkeypatch.setattr(
            agent_controller,
            "_parse_raw_flt_paths",
            lambda content, **kwargs: {
                ".agent/agent_controller.py",
                "tests/test_agent_controller.py",
                "src/module.py",
            },
        )

        # Run pre-handoff
        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"pre-handoff failed: {output}"

        # Verify: tag exists in motor_repo, NOT in workspace
        tag_result = subprocess.run(
            ["git", "rev-parse", f"checkpoint/review-{self._PLAN_ID}^{{}}"],
            capture_output=True,
            text=True,
            cwd=motor_repo,
        )
        assert tag_result.returncode == 0, (
            f"Tag should exist in motor_repo: {tag_result.stderr}"
        )

        tag_in_ws = subprocess.run(
            ["git", "rev-parse", f"checkpoint/review-{self._PLAN_ID}^{{}}"],
            capture_output=True,
            text=True,
            cwd=workspace,
        )
        assert tag_in_ws.returncode != 0, "Tag should NOT exist in workspace"

    def test_cli_pre_handoff_then_mark_ready_uses_ancestral_motor_checkpoint(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """CLI flow must tag the ticket commit after an unrelated motor commit."""
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        # main() exporta AGENT_PROJECT_ROOT a os.environ y monkeypatch solo
        # restaura sys.argv: sin esto la variable se filtra al resto de la suite.
        monkeypatch.setenv("AGENT_PROJECT_ROOT", str(workspace))
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)
        self._create_work_plan(workspace)
        self._create_execution_log(workspace)
        subprocess.run(
            ["git", "add", ".agent"], cwd=workspace, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "add work_plan"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )

        (motor_repo / "src").mkdir(parents=True, exist_ok=True)
        (motor_repo / "src" / "module.py").write_text("# productive change\n")
        subprocess.run(
            ["git", "add", "."], cwd=motor_repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", f"feat({self._PLAN_ID}): implement fix"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )
        delivery_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        (motor_repo / "notes.md").write_text("foreign work\n")
        subprocess.run(
            ["git", "add", "notes.md"], cwd=motor_repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "unrelated work"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )

        self._seed_archival_detector(motor_repo)
        subprocess.run(
            ["git", "add", "scripts/delivery_hygiene_check.py"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "seed test detector"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                self._PLAN_CONTENT
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        monkeypatch.setattr(
            agent_controller, "_check_implementation_evidence", lambda _: []
        )
        monkeypatch.setattr(
            agent_controller, "_emit_builder_exit", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller, "_sync_mark_ready_targets", lambda *a, **kw: None
        )
        monkeypatch.setattr(agent_controller, "_reset_circuit_breaker", lambda _: None)
        monkeypatch.setattr(
            agent_controller, "_release_builder_lock", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller, "_auto_archive_closed_artifacts", lambda: None
        )
        monkeypatch.setattr(
            agent_controller,
            "_read_deliverable_type",
            lambda content, default="code": "code",
        )
        monkeypatch.setattr(
            agent_controller,
            "_parse_raw_flt_paths",
            lambda content, **kwargs: {
                ".agent/agent_controller.py",
                "tests/test_agent_controller.py",
                "src/module.py",
            },
        )

        def run_cli(*args: str) -> tuple[int, str]:
            monkeypatch.setattr(
                sys,
                "argv",
                ["agent_controller.py", *args, "--project-root", str(workspace)],
            )
            return self._capture_output(agent_controller.main)

        pre_code, pre_output = run_cli("--pre-handoff")
        assert pre_code == 0, pre_output
        tagged_sha = subprocess.run(
            ["git", "rev-parse", f"checkpoint/review-{self._PLAN_ID}^{{}}"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert tagged_sha == delivery_sha

        ready_code, ready_output = run_cli("--mark-ready")
        assert ready_code == 0, ready_output
        assert (
            "marked as ready" in ready_output.lower() or "Motor scope" in ready_output
        )

    def test_mark_ready_finds_checkpoint_in_motor(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """--mark-ready in external-motor topology must find the checkpoint tag in repo_motor.

        Regression: after --pre-handoff creates the tag in motor_repo,
        --mark-ready must validate it via _resolve_motor_checkpoint_files.
        """
        # Setup: motor repo and workspace as separate directories
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)
        self._create_work_plan(workspace)
        self._create_execution_log(workspace)

        # Create a productive commit in motor repo with the ticket ID
        (motor_repo / "src").mkdir(parents=True, exist_ok=True)
        (motor_repo / "src" / "module.py").write_text("# productive change")
        subprocess.run(
            ["git", "add", "."], cwd=motor_repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", f"feat({self._PLAN_ID}): implement fix"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )

        # Create the checkpoint tag in motor_repo (as pre-handoff would)
        subprocess.run(
            [
                "git",
                "tag",
                "-a",
                f"checkpoint/review-{self._PLAN_ID}",
                "-m",
                f"Checkpoint M3 for {self._PLAN_ID}",
            ],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )

        # Monkey-patch the controller to use our temp repos
        self._seed_archival_detector(motor_repo)
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)

        # Patch read_file
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                self._PLAN_CONTENT
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )

        # Patch _ensure_active_builder_round to pass
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )

        # Patch BUS_AVAILABLE to False to avoid bus dependency
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)

        # Patch _check_implementation_evidence to pass
        monkeypatch.setattr(
            agent_controller, "_check_implementation_evidence", lambda plan_id: []
        )

        # Patch _run_pre_handoff_guard to pass (we already have the tag)
        monkeypatch.setattr(
            agent_controller,
            "_run_pre_handoff_guard",
            lambda plan_id, json_output: {"valid": True},
        )

        # Patch _emit_builder_exit to no-op
        monkeypatch.setattr(
            agent_controller, "_emit_builder_exit", lambda *a, **kw: None
        )

        # Patch _sync_mark_ready_targets to no-op
        monkeypatch.setattr(
            agent_controller, "_sync_mark_ready_targets", lambda *a, **kw: None
        )

        # Patch _reset_circuit_breaker to no-op
        monkeypatch.setattr(
            agent_controller, "_reset_circuit_breaker", lambda plan_id: None
        )

        # Patch _release_builder_lock to no-op
        monkeypatch.setattr(
            agent_controller, "_release_builder_lock", lambda *a, **kw: None
        )

        # Patch _auto_archive_closed_artifacts to no-op
        monkeypatch.setattr(
            agent_controller, "_auto_archive_closed_artifacts", lambda: None
        )

        # Patch _read_deliverable_type to return "code"
        monkeypatch.setattr(
            agent_controller,
            "_read_deliverable_type",
            lambda content, default="code": "code",
        )

        # Patch _parse_raw_flt_paths to return our FLT paths
        monkeypatch.setattr(
            agent_controller,
            "_parse_raw_flt_paths",
            lambda content, **kwargs: {
                ".agent/agent_controller.py",
                "tests/test_agent_controller.py",
                "src/module.py",
            },
        )

        # Run mark-ready
        code, output = self._capture_output(
            lambda: agent_controller._handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )
        )

        assert code == 0, f"mark-ready failed: {output}"
        assert "marked as ready" in output.lower() or "Motor scope" in output, (
            f"Unexpected output: {output}"
        )

    def _setup_mark_ready_motor_topology(
        self, tmp_path: Path, monkeypatch
    ) -> tuple[Path, Path]:
        """Wire a real motor+workspace topology for a passing --mark-ready run.

        WOT-2026-011h helper: reproduces the green path of
        test_mark_ready_finds_checkpoint_in_motor (productive motor commit, M3 tag,
        all collaborators patched to no-op) and returns (motor_repo, workspace).
        Callers override _auto_archive_closed_artifacts to inject (or not) the
        archival limbo, exercising the REAL mark-ready path, not a helper in isolation.
        """
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)
        self._create_work_plan(workspace)
        self._create_execution_log(workspace)

        (motor_repo / "src").mkdir(parents=True, exist_ok=True)
        (motor_repo / "src" / "module.py").write_text("# productive change")
        subprocess.run(
            ["git", "add", "."], cwd=motor_repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", f"feat({self._PLAN_ID}): implement fix"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "tag",
                "-a",
                f"checkpoint/review-{self._PLAN_ID}",
                "-m",
                f"Checkpoint M3 for {self._PLAN_ID}",
            ],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )

        self._seed_archival_detector(motor_repo)

        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                self._PLAN_CONTENT
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        monkeypatch.setattr(
            agent_controller, "_check_implementation_evidence", lambda plan_id: []
        )
        monkeypatch.setattr(
            agent_controller,
            "_run_pre_handoff_guard",
            lambda plan_id, json_output: {"valid": True},
        )
        monkeypatch.setattr(
            agent_controller, "_emit_builder_exit", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller, "_sync_mark_ready_targets", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller, "_reset_circuit_breaker", lambda plan_id: None
        )
        monkeypatch.setattr(
            agent_controller, "_release_builder_lock", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller,
            "_read_deliverable_type",
            lambda content, default="code": "code",
        )
        monkeypatch.setattr(
            agent_controller,
            "_parse_raw_flt_paths",
            lambda content, **kwargs: {
                ".agent/agent_controller.py",
                "tests/test_agent_controller.py",
                "src/module.py",
            },
        )
        return motor_repo, workspace

    @staticmethod
    def _seed_archival_detector(motor_repo: Path) -> None:
        """Copy the real delivery_hygiene_check into a patched motor_repo.

        WOT-2026-011h: --mark-ready now resolves check_archive_rename_complete from
        _MOTOR_ROOT/scripts. Tests that patch _MOTOR_ROOT to a temp dir must seed the
        detector there, otherwise the new fail-closed guard (correctly) blocks.
        """
        import shutil as _shutil

        real_motor_root = Path(agent_controller.__file__).resolve().parent.parent
        (motor_repo / "scripts").mkdir(parents=True, exist_ok=True)
        _shutil.copy2(
            real_motor_root / "scripts" / "delivery_hygiene_check.py",
            motor_repo / "scripts" / "delivery_hygiene_check.py",
        )

    @staticmethod
    def _inject_archival_limbo(workspace: Path) -> None:
        """Create the real `D old + ?? new` archival limbo in the workspace git.

        Commits a closed STRATEGY_ artifact, then moves it into _archive/plan_audit/
        with shutil.move WITHOUT committing -- exactly what _auto_archive_closed_artifacts
        does. Git then shows the original as deleted and the archived copy as untracked.
        """
        import shutil

        collab = workspace / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        artifact = collab / "STRATEGY_WT-2026-245b.md"
        artifact.write_text("# closed strategy\n")
        subprocess.run(
            ["git", "add", str(artifact)],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "add closed STRATEGY artifact"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        archive_dir = collab / "_archive" / "plan_audit"
        archive_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(artifact), str(archive_dir / artifact.name))

    def test_mark_ready_blocks_when_archive_leaves_uncommitted_rename(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-011h FAIL-without: if mark-ready's auto-archive leaves the
        `D old + ?? new` limbo, mark-ready must fail closed with the stable reason
        archive_rename_uncommitted, BEFORE reaching READY_FOR_REVIEW."""
        _motor, workspace = self._setup_mark_ready_motor_topology(tmp_path, monkeypatch)

        # The auto-archive step is what creates the limbo in the real path.
        monkeypatch.setattr(
            agent_controller,
            "_auto_archive_closed_artifacts",
            lambda: self._inject_archival_limbo(workspace),
        )

        code, output = self._capture_output(
            lambda: agent_controller._handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )
        )

        assert code == 1, f"mark-ready should block on archival limbo: {output}"
        assert "archive_rename_uncommitted" in output, (
            f"diagnostic must carry the stable reason: {output}"
        )
        # Remediation must name origin, destino and the exact reconcile command.
        assert "STRATEGY_WT-2026-245b.md" in output
        assert "_archive/plan_audit/" in output
        assert "git add" in output and "git commit" in output, (
            f"diagnostic must surface the reconcile command, not auto-commit: {output}"
        )
        # And it must NOT have auto-committed the rename (no auto-commit invariant):
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=workspace,
            capture_output=True,
            text=True,
        )
        assert "STRATEGY_WT-2026-245b.md" in status.stdout, (
            "the rename must remain uncommitted (the guard never auto-commits)"
        )

    def test_mark_ready_clean_archive_reaches_ready_for_review(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-011h PASS-with: a clean auto-archive (no limbo) must still reach
        READY_FOR_REVIEW. No false positive from the new barrier."""
        _motor, _workspace = self._setup_mark_ready_motor_topology(
            tmp_path, monkeypatch
        )
        # Clean archive: no-op (nothing to archive) -> no limbo.
        monkeypatch.setattr(
            agent_controller, "_auto_archive_closed_artifacts", lambda: None
        )

        code, output = self._capture_output(
            lambda: agent_controller._handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )
        )

        assert code == 0, f"clean mark-ready must pass: {output}"
        assert "archive_rename_uncommitted" not in output

    def test_mark_ready_archive_guard_fails_closed_on_detector_error(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-011h: the new guard must fail closed if the detector cannot run
        (guard parity with pre_handoff_guard), never silently pass."""
        _motor, _workspace = self._setup_mark_ready_motor_topology(
            tmp_path, monkeypatch
        )
        monkeypatch.setattr(
            agent_controller, "_auto_archive_closed_artifacts", lambda: None
        )

        # Force the guard's internal detector load to raise; the guard must block.
        import importlib

        real_spec_from_file = importlib.util.spec_from_file_location

        def _fake_spec(name, location, *a, **kw):
            if "delivery_hygiene_check" in str(location):
                raise RuntimeError("simulated detector load failure")
            return real_spec_from_file(name, location, *a, **kw)

        monkeypatch.setattr(importlib.util, "spec_from_file_location", _fake_spec)

        code, output = self._capture_output(
            lambda: agent_controller._handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )
        )

        assert code == 1, f"guard must fail closed on detector error: {output}"
        assert "archive_rename_guard_error" in output

    def test_check_mark_ready_archive_rename_blocks_on_dirty_detector(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-011h robust barrier: `_check_mark_ready_archive_rename` itself
        must return a block dict (stable reason archive_rename_uncommitted) when the
        detector reports an uncommitted rename, and None when clean.

        This tests the guard helper DIRECTLY with an injected detector, so it is
        FAIL-without/PASS-with by construction: it does not depend on git seeding,
        the full mark-ready flow, or _MOTOR_ROOT resolution. If the 011h helper is
        removed (controller reverted), this test errors at attribute access; if the
        helper stops mapping a failed detector to the stable reason, it fails.
        """
        # The helper must exist (controller carries the 011h fix). With the
        # controller reverted (no 011h), this attribute is gone and the test errors.
        assert hasattr(agent_controller, "_check_mark_ready_archive_rename"), (
            "011h helper _check_mark_ready_archive_rename is missing"
        )

        # Use the REAL detector (delivery_hygiene_check) over a temp git repo.
        # _MOTOR_ROOT must carry the real script so the helper resolves it; PROJECT_ROOT
        # is the temp repo whose tree we make dirty/clean.
        real_motor_root = Path(agent_controller.__file__).resolve().parent.parent
        repo = tmp_path / "repo"
        self._init_git_repo(repo)
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", real_motor_root)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", repo)

        # CLEAN tree first -> helper must return None (no false positive).
        assert agent_controller._check_mark_ready_archive_rename() is None, (
            "clean tree must not trigger the archival-rename guard"
        )

        # Now create the REAL `D old + ?? new` limbo and re-check -> must block.
        self._inject_archival_limbo(repo)
        block = agent_controller._check_mark_ready_archive_rename()
        assert block is not None, (
            "guard must block when the archival rename is uncommitted"
        )
        assert block["reason"] == "archive_rename_uncommitted", block
        assert any(
            "origen:" in d or "STRATEGY_WT-2026-245b.md" in d for d in block["details"]
        ), f"diagnostic must name the renamed artifact: {block}"

    def test_pre_handoff_repo_destino_authority_tags_workspace(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """repo_destino-authority tickets must create M3 in the destination repo."""
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)
        self._create_execution_log(workspace)

        (workspace / ".agent" / "collaboration" / "work_plan.md").write_text(
            self._DESTINO_PLAN_CONTENT
        )
        subprocess.run(
            ["git", "add", ".agent"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add operational state"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        (workspace / "app.py").write_text("print('destino')\n")

        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                self._DESTINO_PLAN_CONTENT
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        monkeypatch.setattr(agent_controller, "_reset_circuit_breaker", lambda _: None)
        monkeypatch.setattr(
            agent_controller, "_capture_builder_session", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller,
            "get_changed_files",
            lambda: {str((workspace / "app.py").resolve())},
        )

        import bus.evidence

        monkeypatch.setattr(
            bus.evidence,
            "motor_uncommitted_productive",
            lambda root: set(),
        )

        code, output = self._capture_output(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"pre-handoff failed: {output}"

        tag_in_ws = subprocess.run(
            ["git", "rev-parse", f"checkpoint/review-{self._PLAN_ID}^{{}}"],
            capture_output=True,
            text=True,
            cwd=workspace,
        )
        assert tag_in_ws.returncode == 0, (
            f"Tag should exist in workspace: {tag_in_ws.stderr}"
        )

        tag_in_motor = subprocess.run(
            ["git", "rev-parse", f"checkpoint/review-{self._PLAN_ID}^{{}}"],
            capture_output=True,
            text=True,
            cwd=motor_repo,
        )
        assert tag_in_motor.returncode != 0, "Tag should NOT exist in motor repo"

    def test_mark_ready_repo_destino_authority_uses_workspace_checkpoint(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """repo_destino-authority mark-ready must not require a motor commit."""
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)
        self._create_execution_log(workspace)

        (workspace / ".agent" / "collaboration" / "work_plan.md").write_text(
            self._DESTINO_PLAN_CONTENT
        )
        subprocess.run(
            ["git", "add", ".agent"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add operational state"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        (workspace / "app.py").write_text("print('destino')\n")
        subprocess.run(
            ["git", "add", "app.py"], cwd=workspace, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", f"feat({self._PLAN_ID}): destination delivery"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "tag",
                "-a",
                f"checkpoint/review-{self._PLAN_ID}",
                "-m",
                f"Checkpoint M3 for {self._PLAN_ID}",
            ],
            cwd=workspace,
            check=True,
            capture_output=True,
        )

        self._seed_archival_detector(motor_repo)
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                self._DESTINO_PLAN_CONTENT
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        monkeypatch.setattr(
            agent_controller, "_check_implementation_evidence", lambda plan_id: []
        )
        monkeypatch.setattr(
            agent_controller,
            "_run_pre_handoff_guard",
            lambda plan_id, json_output: {"valid": True},
        )
        monkeypatch.setattr(
            agent_controller, "_emit_builder_exit", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller, "_sync_mark_ready_targets", lambda *a, **kw: None
        )
        monkeypatch.setattr(agent_controller, "_reset_circuit_breaker", lambda _: None)
        monkeypatch.setattr(
            agent_controller, "_release_builder_lock", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            agent_controller, "_auto_archive_closed_artifacts", lambda: None
        )

        code, output = self._capture_output(
            lambda: agent_controller._handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )
        )

        assert code == 0, f"mark-ready failed: {output}"
        assert "Destination scope" in output

    def test_mark_ready_blocks_when_checkpoint_missing_in_motor(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """--mark-ready must block when checkpoint tag is missing from repo_motor.

        Negative test: even if the workspace has a .git, the tag must be in
        motor_repo. Without the tag, mark-ready must fail.
        """
        # Setup: motor repo and workspace as separate directories
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)
        self._create_work_plan(workspace)
        self._create_execution_log(workspace)

        # Create a productive commit in motor repo (WITHOUT checkpoint tag)
        (motor_repo / "src").mkdir(parents=True, exist_ok=True)
        (motor_repo / "src" / "module.py").write_text("# productive change")
        subprocess.run(
            ["git", "add", "."], cwd=motor_repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", f"feat({self._PLAN_ID}): implement fix"],
            cwd=motor_repo,
            check=True,
            capture_output=True,
        )

        # Monkey-patch the controller to use our temp repos
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)

        # Patch read_file
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                self._PLAN_CONTENT
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )

        # Patch _ensure_active_builder_round to pass
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )

        # Patch BUS_AVAILABLE to False
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)

        # Patch _check_implementation_evidence to pass
        monkeypatch.setattr(
            agent_controller, "_check_implementation_evidence", lambda plan_id: []
        )

        # Patch _run_pre_handoff_guard to pass (guard doesn't check motor)
        monkeypatch.setattr(
            agent_controller,
            "_run_pre_handoff_guard",
            lambda plan_id, json_output: {"valid": True},
        )

        # Patch _read_deliverable_type to return "code"
        monkeypatch.setattr(
            agent_controller,
            "_read_deliverable_type",
            lambda content, default="code": "code",
        )

        # Run mark-ready - should fail because checkpoint tag is missing
        code, output = self._capture_output(
            lambda: agent_controller._handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )
        )

        assert code != 0, f"mark-ready should have blocked without checkpoint: {output}"
        assert (
            "No valid motor checkpoint" in output
            or "motor_checkpoint_missing" in output
        ), f"Expected motor checkpoint error: {output}"

    def test_non_code_ticket_not_blocked_by_motor_checkpoint_guard(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Non-code tickets must NOT be blocked by the external-motor checkpoint guard.

        Regression: the new _MOTOR_ROOT verification in _run_pre_handoff_guard()
        must skip documentation/research/analysis tickets, otherwise mark-ready
        would block them before reaching the non-code bypass in the motor scope gate.
        """
        # Setup: motor repo and workspace as separate directories
        motor_repo = tmp_path / "motor"
        workspace = tmp_path / "workspace"
        self._init_git_repo(motor_repo)
        self._init_git_repo(workspace)
        self._create_work_plan(workspace)
        self._create_execution_log(workspace)

        # Monkey-patch the controller to use our temp repos
        self._seed_archival_detector(motor_repo)
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor_repo)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", workspace)

        # Commit .agent in workspace so the guard doesn't report dirty tree
        subprocess.run(
            ["git", "add", ".agent"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Add .agent directory"],
            cwd=workspace,
            check=True,
            capture_output=True,
        )

        # Patch read_file to return a DOCUMENTATION plan
        _doc_plan = self._PLAN_CONTENT.replace(
            "deliverable_type:** code", "deliverable_type:** documentation"
        )
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                _doc_plan
                if "work_plan" in str(path).lower()
                else (
                    "# Execution Log\n\n**Estado:** IN_PROGRESS\n"
                    if "execution_log" in str(path).lower()
                    else ""
                )
            ),
        )

        # Patch _ensure_active_builder_round to pass
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )

        # Patch BUS_AVAILABLE to False
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)

        # Patch _check_implementation_evidence to pass
        monkeypatch.setattr(
            agent_controller, "_check_implementation_evidence", lambda plan_id: []
        )

        # Patch _emit_builder_exit to no-op
        monkeypatch.setattr(
            agent_controller, "_emit_builder_exit", lambda *a, **kw: None
        )

        # Patch _sync_mark_ready_targets to no-op
        monkeypatch.setattr(
            agent_controller, "_sync_mark_ready_targets", lambda *a, **kw: None
        )

        # Patch _reset_circuit_breaker to no-op
        monkeypatch.setattr(
            agent_controller, "_reset_circuit_breaker", lambda plan_id: None
        )

        # Patch _release_builder_lock to no-op
        monkeypatch.setattr(
            agent_controller, "_release_builder_lock", lambda *a, **kw: None
        )

        # Patch _auto_archive_closed_artifacts to no-op
        monkeypatch.setattr(
            agent_controller, "_auto_archive_closed_artifacts", lambda: None
        )

        # Patch _check_log_has_evidence to pass
        monkeypatch.setattr(agent_controller, "_check_log_has_evidence", lambda: True)

        # Patch _check_log_has_quality_gate_evidence to pass
        monkeypatch.setattr(
            agent_controller,
            "_check_log_has_quality_gate_evidence",
            lambda dt="code": True,
        )

        # Run mark-ready - must NOT block even though no checkpoint tag exists
        code, output = self._capture_output(
            lambda: agent_controller._handle_mark_ready(
                scope_override=None, json_output=False, force_mode=False
            )
        )

        assert code == 0, (
            f"Non-code mark-ready should pass without checkpoint: {output}"
        )

    @staticmethod
    def _capture_output(func):
        """Run func capturing stdout+stderr, return (exit_code, combined_text)."""
        from io import StringIO

        captured_out = StringIO()
        captured_err = StringIO()
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        sys.stdout = captured_out
        sys.stderr = captured_err
        try:
            code = func()
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        combined = captured_out.getvalue() + captured_err.getvalue()
        return code, combined

    @staticmethod
    def _capture_streams(func):
        """Run func capturing stdout+stderr separately, return (exit_code, out_text, err_text)."""
        from io import StringIO

        captured_out = StringIO()
        captured_err = StringIO()
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        sys.stdout = captured_out
        sys.stderr = captured_err
        try:
            code = func()
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        return code, captured_out.getvalue(), captured_err.getvalue()


# =============================================================================
# WT-2026-249a: CLI contract hardening - stderr vs returncode
# =============================================================================


class TestCliContractStaleOrphan:
    """WT-2026-249a: stale_builder_orphan must not write to stderr when exit 0."""

    _PLAN_ID = "WT-2026-249a"
    _PLAN_CONTENT = f"""# Work Plan

## Metadata
- **ID:** {_PLAN_ID}
- **Estado:** APPROVED

## Files Likely Touched
- .agent/agent_controller.py
"""

    def _setup(self, monkeypatch):
        """Minimal mocks: post-success bus state, active round mismatch."""
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: self._PLAN_CONTENT if "work_plan" in str(x).lower() else "",
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (
                False,
                1,
                "stale Builder round 1; active round is 2",
            ),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        emit_mock = MagicMock()
        monkeypatch.setattr(agent_controller, "event_bus", MagicMock(emit=emit_mock))
        # Simulate a post-success bus state (ticket already READY_FOR_REVIEW)
        mock_event = MagicMock()
        mock_event.to_dict.return_value = {
            "event_type": "STATE_CHANGED",
            "payload": {"to_state": "READY_FOR_REVIEW"},
        }
        agent_controller.event_bus.read_events.return_value = [mock_event]
        return emit_mock

    def test_stale_orphan_exit_0_stderr_empty(self, monkeypatch):
        """stale_builder_orphan exits 0 with empty stderr (WT-2026-249a)."""
        emit_mock = self._setup(monkeypatch)

        code, out_text, err_text = TestExternalMotorCheckpointTopology._capture_streams(
            lambda: agent_controller._handle_pre_handoff(json_output=False)
        )

        assert code == 0, f"Expected 0, got {code}"
        assert err_text == "", f"stderr must be empty, got: {err_text!r}"
        # Warning should be on stdout instead
        assert "[WARN]" in out_text, f"Warning must appear on stdout, got: {out_text!r}"
        # STALE_BUILDER_ORPHAN event must still be emitted
        orphan_events = [
            call
            for call in emit_mock.call_args_list
            if call.kwargs.get("event_type") == "STALE_BUILDER_ORPHAN"
        ]
        assert orphan_events, "Must emit STALE_BUILDER_ORPHAN event"

    def test_stale_orphan_no_handoff_blocked_event(self, monkeypatch):
        """stale_builder_orphan must NOT emit HANDOFF_BLOCKED when returning 0."""
        emit_mock = self._setup(monkeypatch)

        code, _out_text, _err_text = (
            TestExternalMotorCheckpointTopology._capture_streams(
                lambda: agent_controller._handle_pre_handoff(json_output=False)
            )
        )

        assert code == 0, f"Expected 0, got {code}"
        handoff_events = [
            call
            for call in emit_mock.call_args_list
            if call.kwargs.get("event_type") == "HANDOFF_BLOCKED"
        ]
        assert not handoff_events, "Must NOT emit HANDOFF_BLOCKED for orphan"


class TestCliContractSessionClose:
    """WT-2026-249a: session close wrapper must classify stderr by returncode."""

    _TICKET = "WT-2026-249a"

    def _setup(self, monkeypatch, tmp_path, subprocess_result):
        """Set up mocks for _handle_session_close with a controlled subprocess result."""
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                "# State\nEstado actual: IN_PROGRESS\n"
                if path == agent_controller.STATE_FILE.resolve()
                else ""
            ),
        )
        monkeypatch.setattr(agent_controller, "write_file", lambda p, c: None)
        # Create scripts/session_closeout.py
        script_dir = tmp_path / "scripts"
        script_dir.mkdir()
        (script_dir / "session_closeout.py").write_text("")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", tmp_path)
        # Aisla .session_state.json real en el close exitoso (returncode==0
        # dispara save_session() -- ver fix hermano en TestSessionClose).
        monkeypatch.setattr(agent_controller, "save_session", lambda: None)
        monkeypatch.setattr(
            agent_controller.subprocess,
            "run",
            MagicMock(return_value=subprocess_result),
        )

    def test_session_close_success_no_stderr_propagation(self, monkeypatch, tmp_path):
        """Session close with returncode 0 must NOT propagate stderr."""
        mock_result = MagicMock(
            returncode=0,
            stdout="[OK] Session close completed\n",
            stderr="[WARN] Non-fatal orphan file detected\n",
        )
        self._setup(monkeypatch, tmp_path, mock_result)

        code, out_text, err_text = TestExternalMotorCheckpointTopology._capture_streams(
            lambda: agent_controller._handle_session_close(
                dry_run=False,
                skip_slow=False,
                ticket=None,
                tickets=None,
                force_mode=False,
                json_output=False,
            )
        )

        assert code == 0, f"Expected 0, got {code}"
        # stdout should contain the subprocess output
        assert "[OK] Session close completed" in out_text
        # stderr must be empty despite subprocess having stderr warnings
        assert err_text == "", (
            f"stderr must be empty for returncode==0, got: {err_text!r}"
        )

    def test_session_close_failure_propagates_stderr(self, monkeypatch, tmp_path):
        """Session close with returncode != 0 must propagate stderr."""
        mock_result = MagicMock(
            returncode=1,
            stdout="",
            stderr="[ERROR] Closeout script failed: timeout\n",
        )
        self._setup(monkeypatch, tmp_path, mock_result)

        code, _out_text, err_text = (
            TestExternalMotorCheckpointTopology._capture_streams(
                lambda: agent_controller._handle_session_close(
                    dry_run=False,
                    skip_slow=False,
                    ticket=None,
                    tickets=None,
                    force_mode=False,
                    json_output=False,
                )
            )
        )

        assert code == 1, f"Expected 1, got {code}"
        # stderr must contain the subprocess error
        assert "[ERROR] Closeout script failed: timeout" in err_text, (
            f"stderr must contain subprocess error, got: {err_text!r}"
        )


# =============================================================================
# WT-2026-249b: BUILDER_BRIEF_ exclusion from workspace live-surface guard
# =============================================================================


class TestBuilderBriefExclusion:
    """WT-2026-249b: BUILDER_BRIEF_ must be treated as live surface (non-blocking)
    while UPSTREAM_LEARNINGS.md must remain outside exclusions.

    [NON-REVERSE-CLASSICAL: test of guard prefix logic - the fix is a
    one-line constant addition, behavioural coverage matters.]
    """

    def test_is_live_surface_accepts_builder_brief(self, tmp_path):
        """_is_live_surface() returns True for BUILDER_BRIEF_WT-*.md paths."""
        brief_path = str(
            tmp_path / ".agent" / "collaboration" / "BUILDER_BRIEF_WT-2026-249b.md"
        )
        result = agent_controller._is_live_surface(
            brief_path,
            tmp_path,
            live_files=set(),
            live_dirs=set(),
        )
        assert result is True, "BUILDER_BRIEF_ path should be a live surface, got False"

    def test_is_live_surface_rejects_upstream_learnings(self, tmp_path):
        """_is_live_surface() returns False for UPSTREAM_LEARNINGS.md paths."""
        learnings_path = str(
            tmp_path / ".agent" / "runtime" / "memory" / "UPSTREAM_LEARNINGS.md"
        )
        result = agent_controller._is_live_surface(
            learnings_path,
            tmp_path,
            live_files=set(),
            live_dirs=set(),
        )
        assert result is False, (
            "UPSTREAM_LEARNINGS.md must NOT be a live surface, got True"
        )

    @staticmethod
    def _make_pre_handoff_git_mock():
        """Standard git mock for pre-handoff that succeeds on all operations."""

        def git_mock(cmd, *args, **kwargs):
            cmd_str = " ".join(cmd)
            if "git show HEAD:.opencode/opencode.json" in cmd_str:
                return MagicMock(returncode=1, stdout=b"", stderr=b"")
            if "rev-parse" in cmd_str and "checkpoint" in cmd_str and "^{}" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="")
            if "rev-parse HEAD" in cmd_str:
                return MagicMock(returncode=0, stdout="abc123\n", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "log"]:
                return MagicMock(
                    returncode=0,
                    stdout="abc123\x00WP-2026-173: productive change\n",
                    stderr="",
                )
            if len(cmd) >= 2 and cmd[:2] == ["git", "add"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "commit"]:
                return MagicMock(
                    returncode=0, stdout="[main abc123] commit\n", stderr=""
                )
            if len(cmd) >= 3 and cmd[1] == "tag" and cmd[2] in ("-a", "-d"):
                return MagicMock(returncode=0, stdout="", stderr="")
            if len(cmd) >= 2 and cmd[:2] == ["git", "status"]:
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        return git_mock

    @staticmethod
    def _patch_git_exists(monkeypatch):
        """Patch Path.exists to simulate .git directory."""
        project_root = agent_controller.PROJECT_ROOT.resolve()
        git_path = project_root / ".git"
        original_exists = Path.exists

        def _patched_exists(self_path):
            if str(self_path) == str(git_path):
                return True
            return original_exists(self_path)

        monkeypatch.setattr(Path, "exists", _patched_exists)

    def test_builder_brief_does_not_block_pre_handoff(self, monkeypatch, tmp_path):
        """--pre-handoff must NOT block when the only untracked file is a BUILDER_BRIEF_."""
        from agent_controller import _handle_pre_handoff

        project_root = agent_controller.PROJECT_ROOT.resolve()
        brief_file = str(
            project_root / ".agent" / "collaboration" / "BUILDER_BRIEF_WT-2026-249b.md"
        )

        # The brief file is excluded via _WORKSPACE_EXCLUDED_PREFIXES,
        # so it is removed from the "changed" set before the scope check.
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda x: (
                TestPreHandoff._PLAN_CONTENT if "work_plan" in str(x).lower() else ""
            ),
        )
        monkeypatch.setattr(
            agent_controller,
            "parse_files_likely_touched",
            lambda x: {brief_file},
        )
        monkeypatch.setattr(
            agent_controller,
            "get_changed_files",
            lambda: {brief_file},
        )
        # Same mock-escape closure as TestPreHandoff._setup_basic_mocks: patch
        # the scope_gate seam that assert_work_plan_committed actually calls.
        monkeypatch.setattr(
            motor_checkpoint.scope_gate,
            "get_changed_files",
            lambda *, project_root, motor_root, run_fn=None: {brief_file},
        )
        self._patch_git_exists(monkeypatch)

        # Patch pre-handoff guard and round check to pass
        monkeypatch.setattr(
            agent_controller,
            "_run_pre_handoff_guard",
            lambda plan_id, json_output: {"valid": True},
        )
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda plan_id: (True, 1, None),
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)

        # Patch git operations
        monkeypatch.setattr(
            agent_controller.subprocess, "run", self._make_pre_handoff_git_mock()
        )

        code, output = TestExternalMotorCheckpointTopology._capture_output(
            lambda: _handle_pre_handoff(json_output=False)
        )

        assert code == 0, (
            f"pre-handoff should pass when only BUILDER_BRIEF_ is untracked: "
            f"exit={code}, output={output}"
        )
        assert "Pre-handoff complete" in output, (
            f"Expected success message in output: {output}"
        )

    def test_upstream_learnings_not_in_excluded_prefixes(self):
        """UPSTREAM_LEARNINGS.md must NOT appear in _WORKSPACE_EXCLUDED_PREFIXES."""
        excluded = agent_controller._WORKSPACE_EXCLUDED_PREFIXES
        for prefix in excluded:
            assert "UPSTREAM_LEARNINGS" not in prefix, (
                f"UPSTREAM_LEARNINGS must not be in excluded prefixes, found: {prefix}"
            )


class TestDeliverableTypeFileCongruence:
    """H-009: warn when a doc-type ticket lists a code file as a deliverable.

    Single-direction, informational (never blocking) check. The false-positive
    guard is critical: a .py listed only under '## Read/inspect only' is a source
    to read, NOT a deliverable, and must NOT warn.
    """

    def test_doc_type_with_code_deliverable_warns(self):
        import agent_controller

        plan = (
            "# WP\n"
            "- **deliverable_type:** documentation\n"
            "## Files Likely Touched\n"
            "- docs/GUIDE.md\n"
            "- scripts/thing.py\n"
        )
        warnings = agent_controller._check_deliverable_type(plan)
        assert warnings, "doc-type ticket with a .py deliverable must warn"
        assert "scripts/thing.py" in warnings[0]
        assert "code deliverable" in warnings[0].lower()

    def test_doc_type_code_only_under_read_only_does_not_warn(self):
        """The .py is a source to read, not produced -> no false positive."""
        import agent_controller

        plan = (
            "# WP\n"
            "- **deliverable_type:** documentation\n"
            "## Builder\n"
            "- docs/REPORT.md\n"
            "## Read/inspect only\n"
            "- scripts/source.py\n"
        )
        assert agent_controller._check_deliverable_type(plan) == []

    def test_code_type_with_py_does_not_warn(self):
        """Single-direction: code/mixed are never flagged for listing .py."""
        import agent_controller

        plan = (
            "# WP\n"
            "- **deliverable_type:** code\n"
            "## Files Likely Touched\n"
            "- scripts/feature.py\n"
        )
        assert agent_controller._check_deliverable_type(plan) == []

    def test_research_type_with_only_docs_does_not_warn(self):
        import agent_controller

        plan = (
            "# WP\n"
            "- **deliverable_type:** research\n"
            "## Files Likely Touched\n"
            "- .agent/runtime/compare/report.md\n"
        )
        assert agent_controller._check_deliverable_type(plan) == []


class TestFltUnrecognizedSubheadings:
    """WOT-2026-097a (follow-up): warn when FLT uses a '### ' subheading that
    scope_gate.py cannot route (neither repo_motor/repo_destino nor a documented
    skip marker). Measured against the real corpus: '### Builder' explicit has
    ZERO historical precedent across 53 archived work_plan.md; the pattern that
    IS used (flat Builder bullets + optional '### Read/inspect only') must stay
    silent. scope_gate.py itself is NOT touched: tests/unit/test_scope_gate_topology.py
    ::test_unknown_namespace_lines_ignored pins "unknown namespace is discarded"
    as intentional design -- this check only surfaces the mistake at --validate
    time, at the point of authoring, instead of several steps later as the opaque
    'scope: No repo_motor paths' warning.
    """

    def test_explicit_builder_subheading_warns(self):
        """The exact pattern that triggered this ticket: '### Builder' with paths."""
        import agent_controller

        plan = (
            "# WP\n"
            "- **delivery_authority:** repo_motor\n"
            "## Files Likely Touched\n"
            "### Builder\n"
            "- prompts/some_prompt.md\n"
        )
        warnings = agent_controller._check_flt_unrecognized_subheadings(plan)
        assert warnings, "unrecognized '### Builder' with a real path must warn"
        assert "### Builder" in warnings[0]
        assert "scope_gate.py" in warnings[0]

    def test_flat_builder_bullets_do_not_warn(self):
        """The real, used pattern: Builder deliverables as flat bullets (no '### ')."""
        import agent_controller

        plan = (
            "# WP\n"
            "- **delivery_authority:** repo_motor\n"
            "## Files Likely Touched\n"
            "- scripts/run_pytest_safe.py\n"
            "- tests/unit/test_run_pytest_safe.py\n"
        )
        assert agent_controller._check_flt_unrecognized_subheadings(plan) == []

    def test_read_inspect_only_subheading_does_not_warn(self):
        """The real, used pattern: flat Builder + '### Read/inspect only' after."""
        import agent_controller

        plan = (
            "# WP\n"
            "- **delivery_authority:** repo_motor\n"
            "## Files Likely Touched\n"
            "- scripts/run_pytest_safe.py\n"
            "### Read/inspect only (contexto, NO entregables)\n"
            "- .agent/runtime/pytest-safe/last-run.json\n"
        )
        assert agent_controller._check_flt_unrecognized_subheadings(plan) == []

    def test_manager_only_subheading_does_not_warn(self):
        import agent_controller

        plan = (
            "# WP\n"
            "- **delivery_authority:** repo_motor\n"
            "## Files Likely Touched\n"
            "- scripts/thing.py\n"
            "### Manager-only\n"
            "- scripts/gate.py\n"
        )
        assert agent_controller._check_flt_unrecognized_subheadings(plan) == []

    def test_unrecognized_subheading_with_no_paths_does_not_warn(self):
        """An empty/unused heading has nothing to lose from the discard."""
        import agent_controller

        plan = (
            "# WP\n"
            "- **delivery_authority:** repo_motor\n"
            "## Files Likely Touched\n"
            "### Notas\n"
            "Solo texto explicativo, sin bullets de ruta.\n"
        )
        assert agent_controller._check_flt_unrecognized_subheadings(plan) == []

    def test_recognized_namespaces_do_not_warn(self):
        import agent_controller

        plan = (
            "# WP\n"
            "- **delivery_authority:** repo_motor\n"
            "## Files Likely Touched\n"
            "### repo_motor\n"
            "- scripts/thing.py\n"
            "### repo_destino\n"
            "- .agent/collaboration/backlog.md\n"
        )
        assert agent_controller._check_flt_unrecognized_subheadings(plan) == []

    def test_mutation_verify_matches_real_scope_gate_discard(self):
        """MUTATION: the warned heading must be exactly the one whose paths
        scope_gate.py._parse_flt_section discards as namespace 'unknown' --
        ties this check to the real parser behavior, not an independent guess.
        """
        import agent_controller
        import scope_gate

        plan = (
            "# WP\n"
            "- **delivery_authority:** repo_motor\n"
            "## Files Likely Touched\n"
            "### Builder\n"
            "- prompts/some_prompt.md\n"
        )
        warnings = agent_controller._check_flt_unrecognized_subheadings(plan)
        assert warnings

        _, entries = scope_gate._parse_flt_section(plan.split("\n"))
        unknown_paths = [p for ns, p in entries if ns == "unknown"]
        assert unknown_paths == ["prompts/some_prompt.md"], (
            "the real parser must actually discard this path as 'unknown' -- "
            "otherwise this test is not reproducing the defect it claims to catch"
        )

        buckets = scope_gate.parse_flt_raw_buckets(
            plan, delivery_authority="repo_motor"
        )
        assert "prompts/some_prompt.md" not in buckets["motor"], (
            "if the real discard ever stops happening (e.g. scope_gate.py changes "
            "without updating this check), this warning becomes stale noise -- "
            "re-evaluate whether the check is still needed"
        )


class TestValidateJsonTotals:
    """WOT-2026-014q: _handle_validate JSON must expose total_errors and total_warnings as ints."""

    def test_total_keys_expose_zero_not_category_count(self, tmp_path, monkeypatch):
        """total_errors and total_warnings must be 0 when all categories are empty lists.

        Anti-floor: with 7 empty categories, a naive len(errors) would return 7,
        not 0. The fix exposes total_errors = sum(len(v) for v in errors.values()) = 0.
        Without the fix, data["total_errors"] raises KeyError.
        """
        import agent_controller

        # validate_state_files returns 7 categories all with empty lists
        # A broken consumer counting len(errors) would get 7, not 0.
        seven_empty_categories = {
            "cat_a": [],
            "cat_b": [],
            "cat_c": [],
            "cat_d": [],
            "cat_e": [],
            "cat_f": [],
            "cat_g": [],
        }
        monkeypatch.setattr(
            agent_controller, "validate_state_files", lambda: seven_empty_categories
        )

        # All other collaborators return neutral/empty results
        # (same technique as TestTicketProseIntegration)
        fake_work_plan = tmp_path / "work_plan.md"
        fake_work_plan.write_text("# Plan\n", encoding="utf-8")
        fake_collab = tmp_path / "collab"
        fake_collab.mkdir()
        monkeypatch.setattr(agent_controller, "WORK_PLAN", fake_work_plan)
        monkeypatch.setattr(agent_controller, "get_collab_dir", lambda: fake_collab)

        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda x: {}
        )
        monkeypatch.setattr(agent_controller, "read_file", lambda x: "")
        monkeypatch.setattr(agent_controller, "get_status", lambda x, y: "APPROVED")
        monkeypatch.setattr(
            agent_controller, "_check_scope_for_validate", lambda x, y: ([], [])
        )
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda x, y: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda x, y, z: {"errors": [], "warnings": []},
        )
        monkeypatch.setattr(
            agent_controller,
            "_validate_contract_gap_coherence",
            lambda x: ([], []),
        )

        # Mock scripts.validate_ticket_prose (imported dynamically inside _handle_validate)
        # Same technique as TestTicketProseIntegration: inject into sys.modules
        mock_prose_module = type(
            "MockProseModule",
            (),
            {
                "validate_ticket_prose": staticmethod(
                    lambda work_plan_path, collab_dir: {
                        "warnings": [],
                        "warning_count": 0,
                    }
                )
            },
        )()
        monkeypatch.setitem(
            sys.modules, "scripts.validate_ticket_prose", mock_prose_module
        )

        # Capture stdout and invoke _handle_validate
        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = agent_controller._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        assert exit_code == 0
        data = json.loads(captured.getvalue())
        # Strict equality: 7 empty categories -> total 0, not 7
        assert data["total_errors"] == 0
        assert data["total_warnings"] == 0


class TestValidateJsonProjectRoot:
    """WOT-2026-044s: JSON identifies the resolved validation subject."""

    @staticmethod
    def _neutralize_validate(tmp_path, monkeypatch):
        """Neutralize _handle_validate collaborators for JSON contract tests."""
        import agent_controller

        monkeypatch.setattr(agent_controller, "validate_state_files", lambda: {})
        fake_work_plan = tmp_path / "work_plan.md"
        fake_work_plan.write_text("# Plan\n", encoding="utf-8")
        fake_collab = tmp_path / "collab"
        fake_collab.mkdir()
        monkeypatch.setattr(agent_controller, "WORK_PLAN", fake_work_plan)
        monkeypatch.setattr(agent_controller, "get_collab_dir", lambda: fake_collab)
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda x: {}
        )
        monkeypatch.setattr(agent_controller, "read_file", lambda x: "")
        monkeypatch.setattr(agent_controller, "get_status", lambda x, y: "APPROVED")
        monkeypatch.setattr(
            agent_controller, "_check_scope_for_validate", lambda x, y: ([], [])
        )
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda x, y: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda x, y, z: {"errors": [], "warnings": []},
        )
        monkeypatch.setattr(
            agent_controller,
            "_validate_contract_gap_coherence",
            lambda x: ([], []),
        )
        mock_prose_module = type(
            "MockProseModule",
            (),
            {
                "validate_ticket_prose": staticmethod(
                    lambda work_plan_path, collab_dir: {
                        "warnings": [],
                        "warning_count": 0,
                    }
                )
            },
        )()
        monkeypatch.setitem(
            sys.modules, "scripts.validate_ticket_prose", mock_prose_module
        )
        return agent_controller

    def test_validate_json_emits_absolute_resolved_project_root(
        self, tmp_path, monkeypatch
    ):
        """JSON publishes the exact absolute resolution used by validation."""
        ac = self._neutralize_validate(tmp_path, monkeypatch)
        supplied_root = tmp_path / "nested" / ".." / "subject"
        expected = supplied_root.resolve()
        monkeypatch.setattr(ac, "PROJECT_ROOT", supplied_root)

        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = ac._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        data = json.loads(captured.getvalue())
        assert exit_code == 0
        assert isinstance(data["project_root"], str)
        assert Path(data["project_root"]).is_absolute()
        assert data["project_root"] == str(expected)
        assert data["project_root"] != str(supplied_root)

    def test_two_project_roots_produce_distinct_field_via_real_cli(self, tmp_path):
        """The real CLI makes distinct roots distinguishable without its argv."""
        roots = [tmp_path / "a" / "p", tmp_path / "b" / "p"]
        values = []
        for root in roots:
            result = subprocess.run(
                [
                    sys.executable,
                    ".agent/agent_controller.py",
                    "--validate",
                    "--json",
                    "--no-heal",
                    "--project-root",
                    root.as_posix(),
                ],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            assert result.returncode in (0, 1), result.stderr
            values.append(json.loads(result.stdout)["project_root"])

        assert values[0] == str(roots[0].resolve())
        assert values[1] == str(roots[1].resolve())
        assert values[0] != values[1]
        assert roots[0].name == roots[1].name

    def test_existing_keys_unchanged_types_and_values(self, tmp_path, monkeypatch):
        """Existing JSON keys remain compatible while project_root is added."""
        ac = self._neutralize_validate(tmp_path, monkeypatch)
        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = ac._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        data = json.loads(captured.getvalue())
        existing_keys = {
            "errors",
            "warnings",
            "total_errors",
            "total_warnings",
            "flt_versionable",
        }
        assert exit_code == 0
        assert existing_keys <= data.keys()
        assert isinstance(data["errors"], dict)
        assert isinstance(data["warnings"], dict)
        assert isinstance(data["total_errors"], int)
        assert data["total_errors"] == 0
        assert isinstance(data["total_warnings"], int)
        assert data["total_warnings"] == 0
        assert "flt_versionable" in data


# ======================================================================
# WOT-2026-019d: PII regression tests for the 12 str(exc)/{exc} sites
# corrected to compose their detail via scope_gate._relativize_scope_path
# instead of exposing exc.filename/str(exc) raw. Follow-up of WOT-2026-019b.
# ======================================================================


class TestPiiSafeExceptionSites:
    """WOT-2026-019d: one regression test per PII-risk site (12 total).

    Each test forces a real OSError at the concrete I/O point of a site, with
    exc.filename set to an absolute path under tmp_path, then asserts the
    resulting message/detail:
    - Does NOT contain the simulated absolute path in full.
    - Does NOT contain str(Path.home()) (the real local username).
    - DOES preserve strerror/errno diagnostic information.

    Mutation-safety note: on Windows, ``str(OSError(errno, strerror,
    filename))`` renders the filename with DOUBLE backslashes
    (``C:\\\\Users\\\\...``), while the test builds ``absolute_path_str`` with
    single backslashes (``str(path)``). A naive
    ``assert absolute_path_str not in captured.out`` is a FALSE-GREEN: it
    passes both with and without the fix, because the separators never match
    even when the raw path leaked. ``_assert_no_pii_leak`` below normalizes
    both sides (collapsing doubled backslashes) AND independently checks a
    bare marker string with no path separators (e.g. a unique tmp_path
    component, standing in for the real local username), which is immune to
    the separator-escaping problem and is the real barrier that must bite the
    mutation.
    """

    @staticmethod
    def _assert_no_pii_leak(output: str, absolute_path_str: str, marker: str) -> None:
        """Assert `output` leaks neither the simulated absolute path nor the
        bare sensitive marker (e.g. username/tmp dir name), immune to
        Windows' doubled-backslash str(OSError) rendering (WOT-2026-019d
        mutation-safety fix)."""
        normalized = output.replace("\\\\", "\\")
        assert absolute_path_str not in output
        assert absolute_path_str not in normalized
        assert marker not in output
        assert marker not in normalized

    def test_capture_builder_session_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Site 900 (_capture_builder_session): session_path.write_text can
        raise OSError; the except must compose the detail via
        scope_gate._relativize_scope_path, never str(exc) raw."""
        import sqlite3

        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)

        home_stub = tmp_path / "home_stub"
        home_stub.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home_stub)
        monkeypatch.setattr(ac.os.environ, "get", lambda *a: "")

        # This is the FIRST candidate _capture_builder_session checks
        # (home_path / ".local" / "share" / "opencode" / "opencode.db").
        db_path = home_stub / ".local" / "share" / "opencode" / "opencode.db"
        db_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE session (id TEXT, title TEXT, time_updated TEXT)")
        conn.execute(
            "INSERT INTO session VALUES (?, ?, ?)",
            ("sess-1", "WOT-2026-019d-R1", "2026-07-05T00:00:00"),
        )
        conn.commit()
        conn.close()

        session_path = tmp_path / "runtime" / "builder_session.json"
        monkeypatch.setattr(ac, "_BUILDER_SESSION_PATH", session_path)

        absolute_path_str = str(session_path)
        real_write_text = Path.write_text

        def fake_write_text(self, *args, **kwargs):
            if self == session_path:
                raise OSError(13, "Permission denied", absolute_path_str)
            return real_write_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fake_write_text)

        result = ac._capture_builder_session("WOT-2026-019d", 1)

        assert result is None
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.out, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.out or "builder_session.json" in captured.out
        assert "Permission denied" in captured.out
        assert "13" in captured.out

    def test_create_human_gate_approval_request_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Site 1007 (_create_human_gate_approval_request):
        store.create_request persists to a file; OSError must be composed
        safely."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(ac, "APPROVAL_SYSTEM_AVAILABLE", True)

        store_path = tmp_path / "runtime" / "approvals" / "store.json"
        absolute_path_str = str(store_path)

        class FakeStore:
            def create_request(self, **kwargs):
                raise OSError(13, "Permission denied", absolute_path_str)

        monkeypatch.setattr(ac, "_get_approval_store", lambda: FakeStore())
        monkeypatch.setattr(ac, "get_human_gate_timeout", lambda: 3600)

        result = ac._create_human_gate_approval_request("WOT-2026-019d")

        assert result is False
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.err, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.err or "store.json" in captured.err
        assert "Permission denied" in captured.err
        assert "13" in captured.err

    def test_auto_archive_closed_artifacts_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Site 1041 (_auto_archive_closed_artifacts):
        archive_collaboration_artifacts moves files under COLLAB_DIR; OSError
        must be composed safely."""
        import importlib.util

        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(ac, "_MOTOR_ROOT", tmp_path)
        monkeypatch.setattr(ac, "COLLAB_DIR", tmp_path / "collaboration")

        script_path = tmp_path / "collaboration" / "some_archived_file.md"
        absolute_path_str = str(script_path)

        real_spec_from_file = importlib.util.spec_from_file_location

        def fake_spec(name, location, *a, **kw):
            if name == "archive_collaboration_artifacts":
                raise OSError(13, "Permission denied", absolute_path_str)
            return real_spec_from_file(name, location, *a, **kw)

        monkeypatch.setattr(importlib.util, "spec_from_file_location", fake_spec)

        ac._auto_archive_closed_artifacts()

        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.out, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.out or "some_archived_file.md" in captured.out
        assert "Permission denied" in captured.out
        assert "13" in captured.out

    def test_check_mark_ready_archive_rename_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch
    ):
        """Site 1085 (_check_mark_ready_archive_rename):
        check_archive_rename_complete inspects the file tree; OSError must be
        composed safely in the returned block dict."""
        import importlib.util

        import agent_controller as ac

        project_root = tmp_path / "repo"
        (project_root / ".git").mkdir(parents=True)
        monkeypatch.setattr(ac, "PROJECT_ROOT", project_root)
        monkeypatch.setattr(ac, "_MOTOR_ROOT", project_root)

        script_path = project_root / "some_dir" / "some_file.md"
        absolute_path_str = str(script_path)

        real_spec_from_file = importlib.util.spec_from_file_location

        def fake_spec(name, location, *a, **kw):
            if name == "delivery_hygiene_check":
                raise OSError(13, "Permission denied", absolute_path_str)
            return real_spec_from_file(name, location, *a, **kw)

        monkeypatch.setattr(importlib.util, "spec_from_file_location", fake_spec)

        block = ac._check_mark_ready_archive_rename()

        assert block is not None
        assert block["reason"] == "archive_rename_guard_error"
        details = " ".join(block["details"])
        self._assert_no_pii_leak(details, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in details or "some_file.md" in details
        assert "Permission denied" in details
        assert "13" in details

    def test_validate_contract_gap_coherence_bus_read_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch
    ):
        """Site 1888 (_validate_contract_gap_coherence, first except):
        bus.read_events -> _read_raw_events does events_path.read_text;
        OSError must be composed safely."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(ac, "BUS_AVAILABLE", True)

        events_path = tmp_path / "runtime" / "events" / "events.jsonl"
        absolute_path_str = str(events_path)

        class FakeBus:
            def read_events(self, ticket_id=None, event_type=None):
                raise OSError(13, "Permission denied", absolute_path_str)

        monkeypatch.setattr(ac, "_get_event_bus", lambda: FakeBus())

        plan_content = (
            "# Work Plan\n## Metadata\n- **ID:** WOT-2026-019d\n"
            "- **Estado:** APPROVED\n"
        )
        errors, _warnings = ac._validate_contract_gap_coherence(plan_content)

        assert errors, "expected a CONTRACT_GAP coherence error"
        joined = " ".join(errors)
        self._assert_no_pii_leak(joined, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in joined or "events.jsonl" in joined
        assert "Permission denied" in joined
        assert "13" in joined

    def test_validate_contract_gap_coherence_cg_scan_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch
    ):
        """Site 1910 (_validate_contract_gap_coherence, second except):
        (contract_gaps_dir / cg_pattern).exists() can re-raise OSError (e.g.
        EACCES); OSError must be composed safely."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(ac, "BUS_AVAILABLE", True)

        class EmptyBus:
            def read_events(self, ticket_id=None, event_type=None):
                return []

        monkeypatch.setattr(ac, "_get_event_bus", lambda: EmptyBus())
        monkeypatch.setattr(ac, "get_agent_dir", lambda: tmp_path / ".agent")

        cg_path = (
            tmp_path / ".agent" / "planning" / "contract_gaps" / "CG-WOT-2026-019d.md"
        )
        absolute_path_str = str(cg_path)
        real_exists = Path.exists

        def fake_exists(self):
            if self == cg_path:
                raise OSError(13, "Permission denied", absolute_path_str)
            return real_exists(self)

        monkeypatch.setattr(Path, "exists", fake_exists)

        plan_content = (
            "# Work Plan\n## Metadata\n- **ID:** WOT-2026-019d\n"
            "- **Estado:** APPROVED\n"
        )
        errors, _warnings = ac._validate_contract_gap_coherence(plan_content)

        assert errors, "expected a CONTRACT_GAP coherence error"
        joined = " ".join(errors)
        self._assert_no_pii_leak(joined, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in joined or "CG-WOT-2026-019d.md" in joined
        assert "Permission denied" in joined
        assert "13" in joined

    def test_create_findings_file_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Site 2219 (create_findings_file): write_file does open(path, 'w');
        OSError must be composed safely."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(ac, "COLLAB_DIR", tmp_path / "collaboration")
        monkeypatch.setattr(ac, "AGENT_DIR", tmp_path / ".agent")

        findings_path = tmp_path / "collaboration" / "findings.md"
        absolute_path_str = str(findings_path)

        def fake_write_file(path, content):
            if path == findings_path:
                raise OSError(13, "Permission denied", absolute_path_str)

        monkeypatch.setattr(ac, "write_file", fake_write_file)

        result = ac.create_findings_file("WOT-2026-019d")

        assert result == findings_path
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.out, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.out or "findings.md" in captured.out
        assert "Permission denied" in captured.out
        assert "13" in captured.out

    def test_run_pre_handoff_guard_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Sites 2890/2891 (_run_pre_handoff_guard, single except block):
        read_file(WORK_PLAN) can raise OSError; a single fix must cover BOTH
        uses of exc (the print and the returned warnings list)."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)

        work_plan_path = tmp_path / "work_plan.md"
        absolute_path_str = str(work_plan_path)

        def fake_read_file(path):
            raise OSError(13, "Permission denied", absolute_path_str)

        monkeypatch.setattr(ac, "read_file", fake_read_file)
        monkeypatch.setattr(ac, "WORK_PLAN", work_plan_path)

        result = ac._run_pre_handoff_guard("WOT-2026-019d", json_output=False)

        assert result == {
            "valid": True,
            "warnings": [w for w in result["warnings"] if "Guard execution error" in w],
        }
        captured = capsys.readouterr()
        warnings_joined = " ".join(result["warnings"])
        self._assert_no_pii_leak(captured.out, absolute_path_str, tmp_path.name)
        self._assert_no_pii_leak(warnings_joined, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.out or "work_plan.md" in captured.out
        assert "Permission denied" in captured.out
        assert "13" in captured.out

    def test_handle_reopen_terminal_ticket_projection_sync_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Site 5342 (_handle_reopen_terminal_ticket): sync_state_projection
        does state_md_path.write_text; OSError must be composed safely."""
        import agent_controller as ac

        ticket_id = "WT-2026-208"
        work_plan_content = (
            "# Work Ticket\n## Metadata\n- **ID:** WT-2026-208\n"
            "- **Estado:** APPROVED\n"
        )

        class FakeEvent:
            def __init__(self):
                self.payload = {"from_state": "IN_PROGRESS", "to_state": "COMPLETED"}

            def to_dict(self):
                return {"event_type": "STATE_CHANGED", "payload": self.payload}

        class FakeBus:
            def __init__(self):
                self.emits = []

            def read_events(self, ticket_id=None, event_type=None):
                return [FakeEvent()]

            def emit(self, *args, **kwargs):
                self.emits.append((args, kwargs))
                return object()

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(
            ac,
            "read_file",
            lambda p: work_plan_content if "work_plan" in str(p) else "",
        )
        monkeypatch.setattr(ac, "BUS_AVAILABLE", True)
        monkeypatch.setattr(ac, "event_bus", FakeBus())
        monkeypatch.setattr(ac, "update_log_status", lambda *_args: True)
        monkeypatch.setattr(ac, "get_runtime_dir", lambda: tmp_path / "runtime")
        monkeypatch.setattr(ac, "get_collab_dir", lambda: tmp_path / "collaboration")

        state_md_path = tmp_path / "collaboration" / "STATE.md"
        absolute_path_str = str(state_md_path)

        def fake_sync_state_projection(**kwargs):
            raise OSError(13, "Permission denied", absolute_path_str)

        monkeypatch.setitem(
            sys.modules,
            "scripts.state_projection_sync",
            type(
                "MockSyncModule",
                (),
                {"sync_state_projection": staticmethod(fake_sync_state_projection)},
            )(),
        )

        rc = ac._handle_reopen_terminal_ticket(ticket_id, False)

        assert rc == 0
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.err, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.err or "STATE.md" in captured.err
        assert "Permission denied" in captured.err
        assert "13" in captured.err

    def test_handle_bootstrap_ticket_projection_sync_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """WOT-2026-070t (_handle_bootstrap_ticket / _sync_state_after_bootstrap):
        sync_state_projection does state_md_path.write_text; OSError must be
        composed safely, same contract as _handle_reopen_terminal_ticket."""
        import agent_controller as ac

        work_plan_content = (
            "# Work Ticket\n## Metadata\n- **ID:** WT-2026-209\n"
            "- **Estado:** APPROVED\n"
        )

        class FakeBus:
            def __init__(self):
                self.emits = []

            def latest_event(self, ticket_id=None, event_type=None):
                return None  # no bootstrap yet -> proceeds to emit + sync

            def emit(self, *args, **kwargs):
                self.emits.append((args, kwargs))
                return object()

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(
            ac,
            "read_file",
            lambda p: work_plan_content if "work_plan" in str(p) else "",
        )
        monkeypatch.setattr(ac, "BUS_AVAILABLE", True)
        monkeypatch.setattr(ac, "event_bus", FakeBus())
        monkeypatch.setattr(ac, "get_runtime_dir", lambda: tmp_path / "runtime")
        monkeypatch.setattr(ac, "get_collab_dir", lambda: tmp_path / "collaboration")

        state_md_path = tmp_path / "collaboration" / "STATE.md"
        absolute_path_str = str(state_md_path)

        def fake_sync_state_projection(**kwargs):
            raise OSError(13, "Permission denied", absolute_path_str)

        monkeypatch.setitem(
            sys.modules,
            "scripts.state_projection_sync",
            type(
                "MockSyncModule",
                (),
                {"sync_state_projection": staticmethod(fake_sync_state_projection)},
            )(),
        )

        rc = ac._handle_bootstrap_ticket(False)

        assert rc == 0
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.err, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.err or "STATE.md" in captured.err
        assert "Permission denied" in captured.err
        assert "13" in captured.err

    def test_handle_bootstrap_ticket_generic_exception_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """WOT-2026-070t follow-up (bucle L720, lente BA06 fanout-dif): la
        rama `except Exception` generica de `_sync_state_after_bootstrap`
        NO tenia la composicion PII-safe que si tiene la rama `OSError` --
        una excepcion no-OSError cuyo `str()` contuviera una ruta absoluta
        fugaba sin redaccion, y esa superficie no tenia test (solo la rama
        OSError se ejercia). Reproduce con un `RuntimeError` (no OSError,
        cae en `except Exception`) cuyo mensaje incrusta la ruta absoluta
        del `collaboration_dir`."""
        import agent_controller as ac

        work_plan_content = (
            "# Work Ticket\n## Metadata\n- **ID:** WT-2026-210\n"
            "- **Estado:** APPROVED\n"
        )

        class FakeBus:
            def __init__(self):
                self.emits = []

            def latest_event(self, ticket_id=None, event_type=None):
                return None

            def emit(self, *args, **kwargs):
                self.emits.append((args, kwargs))
                return object()

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(
            ac,
            "read_file",
            lambda p: work_plan_content if "work_plan" in str(p) else "",
        )
        monkeypatch.setattr(ac, "BUS_AVAILABLE", True)
        monkeypatch.setattr(ac, "event_bus", FakeBus())
        monkeypatch.setattr(ac, "get_runtime_dir", lambda: tmp_path / "runtime")
        collab_dir = tmp_path / "collaboration"
        monkeypatch.setattr(ac, "get_collab_dir", lambda: collab_dir)

        absolute_collab_str = str(collab_dir)

        def fake_sync_state_projection(**kwargs):
            # No es OSError: cae en la rama `except Exception` generica.
            raise RuntimeError(
                f"internal projection error while reading {absolute_collab_str}/STATE.md"
            )

        monkeypatch.setitem(
            sys.modules,
            "scripts.state_projection_sync",
            type(
                "MockSyncModule",
                (),
                {"sync_state_projection": staticmethod(fake_sync_state_projection)},
            )(),
        )

        rc = ac._handle_bootstrap_ticket(False)

        assert rc == 0
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.err, absolute_collab_str, tmp_path.name)
        assert "internal projection error" in captured.err

    def test_handle_bootstrap_ticket_json_mode_surfaces_sync_failure_as_warning(
        self, tmp_path, monkeypatch, capsys
    ):
        """WOT-2026-070t follow-up (bucle L720, lente BA06 fanout-dif): antes,
        el `[WARN]` de un fallo de sync solo se imprimia cuando
        `not json_output`. En modo `--json` (el que consume la orquestacion
        automatica, p.ej. el launcher) el fallo quedaba completamente
        invisible: el payload solo decia `{"status": "bootstrapped"}`. Ahora
        `_sync_state_after_bootstrap` devuelve el mensaje y el caller lo
        expone en un campo `warnings` del payload JSON cuando aplica."""
        import agent_controller as ac

        work_plan_content = (
            "# Work Ticket\n## Metadata\n- **ID:** WT-2026-211\n"
            "- **Estado:** APPROVED\n"
        )

        class FakeBus:
            def __init__(self):
                self.emits = []

            def latest_event(self, ticket_id=None, event_type=None):
                return None

            def emit(self, *args, **kwargs):
                self.emits.append((args, kwargs))
                return object()

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(
            ac,
            "read_file",
            lambda p: work_plan_content if "work_plan" in str(p) else "",
        )
        monkeypatch.setattr(ac, "BUS_AVAILABLE", True)
        monkeypatch.setattr(ac, "event_bus", FakeBus())
        monkeypatch.setattr(ac, "get_runtime_dir", lambda: tmp_path / "runtime")
        monkeypatch.setattr(ac, "get_collab_dir", lambda: tmp_path / "collaboration")

        def fake_sync_state_projection(**kwargs):
            raise OSError(
                13, "Permission denied", str(tmp_path / "collaboration" / "STATE.md")
            )

        monkeypatch.setitem(
            sys.modules,
            "scripts.state_projection_sync",
            type(
                "MockSyncModule",
                (),
                {"sync_state_projection": staticmethod(fake_sync_state_projection)},
            )(),
        )

        # json_output=True: el modo automatizado que antes silenciaba el fallo.
        rc = ac._handle_bootstrap_ticket(True)

        assert rc == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["status"] == "bootstrapped"
        # MUTATION: sin este fix, "warnings" no existe en el payload y este
        # assert falla -- el fallo de sync era invisible en modo --json.
        assert "warnings" in payload, payload
        assert len(payload["warnings"]) == 1
        assert "Permission denied" in payload["warnings"][0]
        # PII-safe tambien en el payload JSON, no solo en stderr.
        self._assert_no_pii_leak(
            json.dumps(payload),
            str(tmp_path / "collaboration" / "STATE.md"),
            tmp_path.name,
        )

    def test_handle_session_close_subprocess_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Site 5895 (_handle_session_close): subprocess.run raises
        FileNotFoundError (an OSError subclass) with .filename absolute when
        the script/interpreter is missing; OSError must be composed safely."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)

        script_path = tmp_path / "scripts" / "session_closeout.py"
        absolute_path_str = str(script_path)

        def fake_run(cmd, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", absolute_path_str)

        monkeypatch.setattr(ac.subprocess, "run", fake_run)
        monkeypatch.setattr(
            ac, "read_file", lambda path: "Estado actual: IN_PROGRESS\n"
        )

        code = ac._handle_session_close(
            dry_run=False,
            skip_slow=False,
            ticket=None,
            tickets=None,
            force_mode=False,
            json_output=False,
        )

        assert code == 1
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.err, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.err or "session_closeout.py" in captured.err
        assert "No such file or directory" in captured.err
        assert "2" in captured.err

    def test_handle_main_action_scanner_oserror_detail_has_no_absolute_path(
        self, tmp_path, monkeypatch, capsys
    ):
        """Site 5925 (_handle_main_action): context_dir.mkdir/
        output_path.write_text can raise OSError; OSError must be composed
        safely."""
        import agent_controller as ac

        monkeypatch.setattr(ac, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(ac, "SESSION_TRACKER_AVAILABLE", False)
        monkeypatch.setattr(ac, "SCANNER_AVAILABLE", True)

        context_dir = tmp_path / "context"
        absolute_path_str = str(context_dir)

        def fake_scan_project(*args, **kwargs):
            return {}

        monkeypatch.setattr(ac, "scan_project", fake_scan_project)
        monkeypatch.setattr(ac, "get_context_dir", lambda: context_dir)

        def fake_mkdir(self, **kwargs):
            if self == context_dir:
                raise OSError(13, "Permission denied", absolute_path_str)

        monkeypatch.setattr(Path, "mkdir", fake_mkdir)

        # Neutralize downstream best-effort collaborators so the test focuses
        # on the scanner except branch only.
        monkeypatch.setattr(
            ac, "validate_state_files", lambda: {"notifications.md": []}
        )
        monkeypatch.setattr(ac, "archive_old_notifications", lambda: None)
        monkeypatch.setattr(
            ac, "determine_next_action", lambda **kw: {"action": "NONE"}
        )
        monkeypatch.setattr(ac, "should_overwrite_turn", lambda *a, **kw: False)

        code = ac._handle_main_action(
            skip_gates=False,
            json_output=True,
            reset_turn_mode=False,
        )

        assert code == 0
        captured = capsys.readouterr()
        self._assert_no_pii_leak(captured.out, absolute_path_str, tmp_path.name)
        assert "<REPO_ROOT>" in captured.out or "context" in captured.out
        assert "Permission denied" in captured.out
        assert "13" in captured.out


# ======================================================================
# WOT-2026-069a: wiring del gate de versionabilidad del FLT en _handle_validate
# (P2: el gate corre por un camino que corre solo, el --validate; la prueba de
# cableado es que SE EJECUTA, no que se le cite).
# ======================================================================


class TestFltVersionableGateWiring:
    """WOT-2026-069a D2: el gate corre en --validate y su FAIL aterriza."""

    OK_RESULT: ClassVar[dict] = {
        "gate": "flt_versionable",
        "ticket": "WOT-2026-069a",
        "status": "OK",
        "reason": None,
        "delivery_authority": "repo_motor",
        "repo_motor": "M",
        "repo_destino": "D",
        "rutas": 4,
        "inspeccionadas": 4,
        "ignoradas": 0,
        "saltadas": 0,
        "violaciones": [],
        "saltadas_detalle": [],
    }

    FAIL_RESULT: ClassVar[dict] = {
        "gate": "flt_versionable",
        "ticket": "WOT-2026-069a",
        "status": "FAIL",
        "reason": "1 ruta(s) del FLT NO versionable(s) en el repo de entrega",
        "delivery_authority": "repo_motor",
        "repo_motor": "M",
        "repo_destino": "D",
        "rutas": 1,
        "inspeccionadas": 1,
        "ignoradas": 1,
        "saltadas": 0,
        "violaciones": [
            {
                "ruta": "reports/x.md",
                "repo": "M",
                "repo_role": "repo_motor",
                "regla": ".gitignore:1:reports/*",
            }
        ],
        "saltadas_detalle": [],
    }

    def _wire_neutral_validate(self, tmp_path, monkeypatch):
        """Neutraliza todos los colaboradores de _handle_validate (misma
        tecnica que TestValidateJsonTotals) para que el unico factor activo
        sea el gate under test."""
        import agent_controller

        monkeypatch.setattr(agent_controller, "validate_state_files", lambda: {})
        fake_work_plan = tmp_path / "work_plan.md"
        fake_work_plan.write_text("# Plan\n", encoding="utf-8")
        fake_collab = tmp_path / "collab"
        fake_collab.mkdir()
        monkeypatch.setattr(agent_controller, "WORK_PLAN", fake_work_plan)
        monkeypatch.setattr(agent_controller, "get_collab_dir", lambda: fake_collab)
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda x: {}
        )
        monkeypatch.setattr(agent_controller, "read_file", lambda x: "")
        monkeypatch.setattr(agent_controller, "get_status", lambda x, y: "APPROVED")
        monkeypatch.setattr(
            agent_controller, "_check_scope_for_validate", lambda x, y: ([], [])
        )
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda x, y: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda x, y, z: {"errors": [], "warnings": []},
        )
        monkeypatch.setattr(
            agent_controller,
            "_validate_contract_gap_coherence",
            lambda x: ([], []),
        )
        mock_prose_module = type(
            "MockProseModule",
            (),
            {
                "validate_ticket_prose": staticmethod(
                    lambda work_plan_path, collab_dir: {
                        "warnings": [],
                        "warning_count": 0,
                    }
                )
            },
        )()
        monkeypatch.setitem(
            sys.modules, "scripts.validate_ticket_prose", mock_prose_module
        )
        return agent_controller

    def _install_gate_stub(self, monkeypatch, gate_result, calls):
        module = type("MockFltGateModule", (), {})()

        def fake_gate(plan_content):
            calls.append(plan_content)
            return gate_result

        def fake_gate_errors(result):
            if result.get("status") != "FAIL":
                return []
            return [
                f"FLT '{result['violaciones'][0]['ruta']}' NO versionable en repo "
                f"{result['violaciones'][0]['repo']} "
                f"({result['violaciones'][0]['repo_role']}): ignorada por "
                f"{result['violaciones'][0]['regla']} (WOT-2026-069a)"
            ]

        module.flt_paths_not_versionable = fake_gate
        module.gate_errors = fake_gate_errors
        module.format_summary = lambda result: (
            f"flt_versionable [{result['status']}] "
            f"rutas={result['rutas']} ignoradas={result['ignoradas']}"
        )
        monkeypatch.setitem(sys.modules, "scripts.check_flt_versionable", module)

    def test_gate_fail_lands_in_errors_and_json(self, tmp_path, monkeypatch):
        """MUTATION (a): un gate que FALLA debe bloquear --validate con la
        regla nombrada y publicar su denominador en el JSON. Si el gate NO
        estuviera cableado, el FAIL nunca apareceria y este test fallaria."""
        ac = self._wire_neutral_validate(tmp_path, monkeypatch)
        calls: list = []
        self._install_gate_stub(monkeypatch, self.FAIL_RESULT, calls)

        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = ac._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        assert exit_code == 1
        assert calls, "el gate DEBE ejecutarse dentro de --validate"
        data = json.loads(captured.getvalue())
        assert data["flt_versionable"]["status"] == "FAIL"
        errors_blob = json.dumps(data["errors"]["flt_versionable"])
        assert ".gitignore:1:reports/*" in errors_blob

    def test_gate_ok_keeps_validate_green_and_publishes_denominator(
        self, tmp_path, monkeypatch
    ):
        """MUTATION (b): gate OK -> --validate sigue 0/0 y el denominador se
        publica en la clave aditiva del JSON (reportando el gate nuevo)."""
        ac = self._wire_neutral_validate(tmp_path, monkeypatch)
        calls: list = []
        self._install_gate_stub(monkeypatch, self.OK_RESULT, calls)

        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = ac._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        assert exit_code == 0
        assert calls, "el gate DEBE ejecutarse dentro de --validate"
        data = json.loads(captured.getvalue())
        assert data["total_errors"] == 0
        assert data["flt_versionable"]["status"] == "OK"
        assert data["flt_versionable"]["inspeccionadas"] == 4

    def test_broken_gate_fails_validate(self, tmp_path, monkeypatch):
        """Un gate que explota es un ERROR de validate (fail-closed), nunca
        un verde silencioso por no poder medir."""
        ac = self._wire_neutral_validate(tmp_path, monkeypatch)

        def boom(plan_content):
            raise RuntimeError("gate roto")

        module = type("MockFltGateModule", (), {})()
        module.flt_paths_not_versionable = boom
        module.gate_errors = lambda result: []
        module.format_summary = lambda result: "flt_versionable"
        monkeypatch.setitem(sys.modules, "scripts.check_flt_versionable", module)

        from io import StringIO

        captured = StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            exit_code = ac._handle_validate(json_output=True)
        finally:
            sys.stdout = old_stdout

        assert exit_code == 1
        data = json.loads(captured.getvalue())
        errors_blob = json.dumps(data["errors"]["flt_versionable"])
        assert "flt_versionable gate error" in errors_blob


# =============================================================================
# WOT-2026-070t: --bootstrap-ticket debe sincronizar STATE.md, no solo el bus
# =============================================================================
#
# DoD binario de la ficha (backlog.md): (a) STATE.md con ticket VIEJO
# COMPLETED + work_plan.md con ticket NUEVO -> --bootstrap-ticket debe hacer
# que STATE.md CAMBIE (no solo que el stdout lo diga); (b) MUTACION: revertir
# el fix -> el test cae porque STATE.md sigue con el ticket viejo; (c)
# CONTROL NEGATIVO: si STATE.md YA coincide con el ticket activo,
# --bootstrap-ticket no debe reescribirlo innecesariamente (idempotencia).
#
# Subprocess real (CLI completo, no el handler interno) contra un
# --project-root temporal y aislado: ejercita la ruta productiva real
# (parseo de --project-root -> export AGENT_PROJECT_ROOT -> get_collab_dir()/
# get_runtime_dir() resueltos contra el tmp), no un mock de sync_state_projection.


def _bootstrap_project_root(
    tmp_path: Path, *, old_ticket: str, old_status: str, new_ticket: str
) -> Path:
    """Build a throwaway --project-root with a STALE STATE.md and a work_plan
    pointing to a different (new) ticket -- the exact drift shape the ticket
    describes (`ACTIVE_TICKET` left over from the previous cycle)."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "work_plan.md").write_text(
        f"# Plan de Trabajo\n\n- **ID:** {new_ticket}\n- **Estado:** APPROVED\n",
        encoding="utf-8",
    )
    (collab / "STATE.md").write_text(
        f"ACTIVE_TICKET: {old_ticket}\nSTATUS: {old_status}\n",
        encoding="utf-8",
    )
    runtime_events = tmp_path / ".agent" / "runtime" / "events"
    runtime_events.mkdir(parents=True, exist_ok=True)
    # events.jsonl vacio: no hay bus previo para ninguno de los dos tickets.
    (runtime_events / "events.jsonl").write_text("", encoding="utf-8")
    return tmp_path


def _run_bootstrap_ticket(tmp_path: Path) -> subprocess.CompletedProcess:
    controller = PROJECT_ROOT / ".agent" / "agent_controller.py"
    return subprocess.run(
        [
            sys.executable,
            str(controller),
            "--bootstrap-ticket",
            "--json",
            "--project-root",
            str(tmp_path),
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


class TestBootstrapTicketSyncsStateMd:
    """WOT-2026-070t: --bootstrap-ticket debe dejar STATE.md coherente con el
    ticket que acaba de bootstrapear en el bus, no solo emitir el evento."""

    def test_bootstrap_updates_stale_state_md_to_new_ticket(
        self, tmp_path: Path
    ) -> None:
        """(a)+(b) del DoD: STATE.md con ticket viejo COMPLETED debe CAMBIAR
        al ticket nuevo tras --bootstrap-ticket. MUTATION: sin la llamada a
        sync_state_projection en _handle_bootstrap_ticket, STATE.md queda
        con ACTIVE_TICKET=<viejo>/STATUS=COMPLETED y este assert falla.
        """
        old_ticket = "WOT-TEST-070T-OLD"
        new_ticket = "WOT-TEST-070T-NEW"
        project_root = _bootstrap_project_root(
            tmp_path,
            old_ticket=old_ticket,
            old_status="COMPLETED",
            new_ticket=new_ticket,
        )

        result = _run_bootstrap_ticket(project_root)
        assert result.returncode == 0, result.stdout + result.stderr

        state_md = (project_root / ".agent" / "collaboration" / "STATE.md").read_text(
            encoding="utf-8"
        )
        assert new_ticket in state_md, state_md
        assert old_ticket not in state_md, state_md
        assert "STATUS: IN_PROGRESS" in state_md, state_md

    def test_bootstrap_sync_does_not_rewrite_when_state_already_matches(
        self, tmp_path: Path
    ) -> None:
        """(c) del DoD, control negativo REAL: cuando `sync_state_projection`
        SI se ejecuta (no la rama early-return `already_bootstrapped`) y el
        estado en disco YA coincide con el derivado del bus, no debe
        reescribir el fichero -- ni siquiera con bytes identicos.

        WOT-2026-070t, hallazgo del bucle L720 (lente BA06, fanout-dif):
        la version anterior de este test usaba `old_ticket == new_ticket`,
        lo que hace que la 2a invocacion tome la rama `already_bootstrapped`
        (`latest_state_event`) y retorne ANTES de llegar a
        `_sync_state_after_bootstrap`. Verificado por MUTACION: revertido el
        fix del handler (`_sync_state_after_bootstrap` sin llamar), ambas
        invocaciones dejaban el fichero intacto igual -- el test SOBREVIVIA
        a la mutacion, es decir, tenia poder de refutacion CERO sobre este
        fix. Corregido: fuerza que la sync SI se ejecute usando un
        `work_plan.md` cuyo ticket coincide con el `STATE.md` PREVIO (asi
        `--bootstrap-ticket` no toma la rama `already_bootstrapped`: el bus
        esta vacio, emite el evento, y SI invoca la sync), y usa `st_mtime_ns`
        como canario -- una reescritura con bytes identicos SI mueve el
        mtime; solo el camino MATCHED de `sync_state_projection` (Bloque C:
        `if probe_output.result == ProbeResult.MATCHED: return True`, sin
        `write_text`) deja el mtime intacto.
        """
        ticket = "WOT-TEST-070T-IDEMPOTENT"
        project_root = _bootstrap_project_root(
            tmp_path,
            old_ticket=ticket,
            old_status="IN_PROGRESS",
            new_ticket=ticket,
        )
        state_md_path = project_root / ".agent" / "collaboration" / "STATE.md"
        content_before = state_md_path.read_text(encoding="utf-8")
        mtime_before = state_md_path.stat().st_mtime_ns

        # UNICA invocacion: bus vacio -> emite STATE_CHANGED->IN_PROGRESS ->
        # _sync_state_after_bootstrap SI corre -> run_probe deriva IN_PROGRESS
        # (el evento recien emitido) vs markdown IN_PROGRESS (ya declarado en
        # el fixture) -> MATCHED -> sync_state_projection NO escribe.
        result = _run_bootstrap_ticket(project_root)
        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "bootstrapped", (
            "esta invocacion debe tomar la rama de emit+sync real, "
            f"no already_bootstrapped: {payload}"
        )

        content_after = state_md_path.read_text(encoding="utf-8")
        mtime_after = state_md_path.stat().st_mtime_ns

        # MUTATION: si sync_state_projection escribiera incondicionalmente
        # (incluso con bytes identicos), mtime_after > mtime_before. Solo el
        # camino MATCHED-sin-write deja el canario intacto.
        assert content_after == content_before
        assert mtime_after == mtime_before, (
            "STATE.md fue reescrito (mtime cambio) pese a que el estado ya "
            "coincidia -- sync_state_projection no deberia escribir en MATCHED"
        )


class TestCheckBootstrapMismatch:
    """WOT-2026-079c: --bootstrap-ticket es norma, nunca barrera cableada. Esta
    clase cubre _check_bootstrap_mismatch, el check nuevo que --validate corre
    ANTES de los 9 warnings genericos de bus_drift/invariants, para que un
    work_plan.md sobrescrito sin --bootstrap-ticket produzca UN error
    especifico y actionable en vez de forzar al Builder a inferirlo (sintoma
    medido 2026-09-27, WOT-2026-068c)."""

    def _plan(self, ticket_id: str) -> str:
        return f"# Work Plan: {ticket_id}\n\n## Metadata\n**ID:** {ticket_id}\n"

    def _state(self, ticket_id: str) -> str:
        return f"ACTIVE_TICKET: {ticket_id}\nSTATUS: IN_PROGRESS\n"

    def test_mismatch_emits_actionable_error(self) -> None:
        """(a)+(b) del DoD: plan y STATE.md declaran tickets DISTINTOS ->
        error nuevo citando AMBOS ids y el remedio exacto. Reproduce el
        sintoma real de WOT-2026-068c (work_plan.md sobrescrito para un
        ticket nuevo sin correr --bootstrap-ticket)."""
        result = agent_controller._check_bootstrap_mismatch(
            self._plan("WOT-2026-068c"), self._state("WOT-2026-045e")
        )
        assert len(result) == 1
        assert "WORK_PLAN_NOT_BOOTSTRAPPED" in result[0]
        assert "WOT-2026-068c" in result[0]
        assert "WOT-2026-045e" in result[0]
        assert "--bootstrap-ticket" in result[0]

    def test_matching_ticket_is_silent(self) -> None:
        """(c) del DoD, CONTROL NEGATIVO: plan y STATE.md ya coinciden ->
        sin ruido, idempotente -- el caso sano no debe penalizarse."""
        result = agent_controller._check_bootstrap_mismatch(
            self._plan("WOT-2026-079c"), self._state("WOT-2026-079c")
        )
        assert result == []

    def test_seed_neutral_state_is_not_a_mismatch(self) -> None:
        """STATE.md recien cerrado (ACTIVE_TICKET: -) no es un desalineo --
        es el estado sano 'nada activo', no un bootstrap olvidado."""
        result = agent_controller._check_bootstrap_mismatch(
            self._plan("WOT-2026-079c"), "ACTIVE_TICKET: -\nSTATUS: IDLE\n"
        )
        assert result == []

    def test_plan_without_id_line_is_not_a_mismatch(self) -> None:
        """Un work_plan.md seed-neutral (sin **ID:**) tampoco dispara --
        get_plan_id devuelve 'N/A', invalido por diseno."""
        result = agent_controller._check_bootstrap_mismatch(
            "# Work Plan\n\nSin metadata.\n", self._state("WOT-2026-079c")
        )
        assert result == []

    def test_mutation_dropping_the_comparison_breaks_detection(self) -> None:
        """MUTACION (b): si la comparacion colapsara a 'siempre coinciden'
        (el bug que este ticket corrige -- nada compara work_plan.md contra
        STATE.md), el caso de mismatch real dejaria de producir error.
        Prueba de forma DIRECTA (sin reimplementar la mutacion aqui, solo
        fija el contraste): el mismo par (plan, state) que SI produce error
        en test_mismatch_emits_actionable_error debe producir [] si
        ambos ids se leyeran como iguales -- lo que confirma que la deteccion
        depende REALMENTE de comparar ambos valores, no de una constante."""
        same_ticket = "WOT-2026-079c"
        assert (
            agent_controller._check_bootstrap_mismatch(
                self._plan(same_ticket), self._state(same_ticket)
            )
            == []
        )
        assert (
            agent_controller._check_bootstrap_mismatch(
                self._plan(same_ticket), self._state("WOT-2026-999z")
            )
            != []
        ), "cambiar SOLO el ticket de STATE.md debe volver a disparar el error"


class TestAnalysisTicketInvariants:
    """WOT-2026-072c: analysis tickets should skip BUILDER_EXIT/STATE_CHANGED invariants."""

    def test_check_invariants_skips_post_closure_for_analysis(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Analysis tickets in COMPLETED state should not emit BUILDER_EXIT/STATE_CHANGED errors."""
        plan_content = (
            "# Work Plan: WOT-2026-072b\n\n"
            "## Metadata\n"
            "**ID:** WOT-2026-072b\n"
            "**Estado:** COMPLETED\n"
            "- **deliverable_type:** analysis\n\n"
            "## Objetivo\n"
            "Analysis ticket.\n"
        )
        log_content = "**Estado:** COMPLETED\n"
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        result = agent_controller._check_invariants(
            plan_content, log_content, "COMPLETED"
        )
        errors = result["errors"]
        warnings = result["warnings"]
        assert not errors, f"Analysis ticket should have no errors: {errors}"
        assert any("analysis" in w.lower() for w in warnings), (
            f"Expected analysis skip warning, got: {warnings}"
        )

    def test_check_invariants_runs_post_closure_for_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Code tickets in COMPLETED state should still run post-closure invariants."""
        plan_content = (
            "# Work Plan: WOT-2026-099a\n\n"
            "## Metadata\n"
            "**ID:** WOT-2026-099a\n"
            "**Estado:** COMPLETED\n"
            "- **deliverable_type:** code\n\n"
            "## Objetivo\n"
            "Code ticket.\n"
        )
        log_content = "**Estado:** COMPLETED\n"
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        result = agent_controller._check_invariants(
            plan_content, log_content, "COMPLETED"
        )
        warnings = result["warnings"]
        assert not any("analysis" in w.lower() for w in warnings), (
            f"Code ticket should not get analysis skip warning: {warnings}"
        )

    def test_check_bus_drift_skips_for_analysis(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_check_bus_drift should return [] for analysis tickets."""
        plan_content = (
            "# Work Plan: WOT-2026-072b\n\n"
            "## Metadata\n"
            "**ID:** WOT-2026-072b\n"
            "**Estado:** COMPLETED\n"
            "- **deliverable_type:** analysis\n"
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        monkeypatch.setattr(agent_controller, "event_bus", MagicMock())
        result = agent_controller._check_bus_drift(plan_content, "COMPLETED")
        assert result == [], f"Analysis ticket bus drift should be empty: {result}"


class TestDocumentationResearchTicketInvariants:
    """WOT-2026-095g: amplia WOT-2026-072c a documentation/research, que
    AGENTS.md ya agrupa con analysis bajo el mismo contrato (quality gates
    dispatch, review bridge) pero que _check_invariants/_check_bus_drift
    dejaban fuera -- medido en WOT-2026-089n (deliverable_type=documentation,
    cerrado por commit directo, CI de --validate en rojo desde 2026-10-06)."""

    @pytest.mark.parametrize("dtype", ["documentation", "research"])
    def test_check_invariants_skips_post_closure_for_doc_and_research(
        self, dtype: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mutation (teeth): revertir la tupla a solo ("analysis",) deja
        esto en rojo -- documentation/research dejarian de estar exentos."""
        plan_content = (
            "# Work Plan: WOT-2026-095g\n\n"
            "## Metadata\n"
            "**ID:** WOT-2026-095g\n"
            "**Estado:** COMPLETED\n"
            f"- **deliverable_type:** {dtype}\n\n"
            "## Objetivo\n"
            f"{dtype.capitalize()} ticket.\n"
        )
        log_content = "**Estado:** COMPLETED\n"
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        result = agent_controller._check_invariants(
            plan_content, log_content, "COMPLETED"
        )
        errors = result["errors"]
        warnings = result["warnings"]
        assert not errors, f"{dtype} ticket should have no errors: {errors}"
        assert any(dtype in w for w in warnings), (
            f"Expected {dtype} skip warning, got: {warnings}"
        )

    @pytest.mark.parametrize("dtype", ["documentation", "research"])
    def test_check_bus_drift_skips_for_doc_and_research(
        self, dtype: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_check_bus_drift should return [] for documentation/research too."""
        plan_content = (
            "# Work Plan: WOT-2026-095g\n\n"
            "## Metadata\n"
            "**ID:** WOT-2026-095g\n"
            "**Estado:** COMPLETED\n"
            f"- **deliverable_type:** {dtype}\n"
        )
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        monkeypatch.setattr(agent_controller, "event_bus", MagicMock())
        result = agent_controller._check_bus_drift(plan_content, "COMPLETED")
        assert result == [], f"{dtype} ticket bus drift should be empty: {result}"

    def test_check_invariants_still_runs_post_closure_for_code_regression(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regresion: code tickets NO deben colarse en la exencion ampliada."""
        plan_content = (
            "# Work Plan: WOT-2026-095h\n\n"
            "## Metadata\n"
            "**ID:** WOT-2026-095h\n"
            "**Estado:** COMPLETED\n"
            "- **deliverable_type:** code\n\n"
            "## Objetivo\n"
            "Code ticket.\n"
        )
        log_content = "**Estado:** COMPLETED\n"
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
        result = agent_controller._check_invariants(
            plan_content, log_content, "COMPLETED"
        )
        warnings = result["warnings"]
        assert not any(
            "documentation" in w or "research" in w or "analysis" in w for w in warnings
        ), f"Code ticket should not get any bus-exempt skip warning: {warnings}"


# ======================================================================
# WOT-2026-060s: TURN.md / supervisor_state.json sync gate
# ======================================================================


class TestTurnSupervisorSync:
    """WOT-2026-060s: gate que declara la desincronizacion TURN.md / supervisor_state.json."""

    def _write_turn(self, path: Path, plan_id: str) -> Path:
        """Escribe un TURN.md canonico con el Plan ID dado."""
        turn_path = path / "TURN.md"
        turn_path.write_text(
            f"# TURNO ACTUAL\n\n"
            f"**Ultima actualizacion:** 2026-10-01 00:00:00\n\n"
            f"---\n\n"
            f"## Agente Activo\n\n"
            f"| Campo | Valor |\n"
            f"|-------|-------|\n"
            f"| **ROL** | **BUILDER** |\n"
            f"| **Plan ID** | {plan_id} |\n"
            f"| **Tipo** | IMPLEMENT |\n"
            f"| **Accion** | IMPLEMENT |\n"
            f"\n---\n\n"
            f"## Instruccion\n\n"
            f"> Ticket {plan_id} en implementacion.\n",
            encoding="utf-8",
        )
        return turn_path

    def _write_supervisor_state(self, path: Path, ticket: str | None) -> Path:
        """Escribe supervisor_state.json con active_ticket dado (o None)."""
        sup_path = path / "supervisor_state.json"
        sup_path.write_text(
            json.dumps(
                {"active_ticket": ticket, "last_processed_sequence": 1},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return sup_path

    def test_discrepancy_fails_gate_with_diagnostic(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fixture con TURN/supervisor_state discrepanates -> gate falla nombrando superficie."""
        # Crear estructura de directorios
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        # TURN.md dice ticket_A, supervisor_state dice ticket_B
        self._write_turn(collab, "WOT-2026-060a")
        self._write_supervisor_state(runtime, "WOT-2026-060b")

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            runtime / "supervisor_state.json",
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert len(errors) == 1
        assert "WOT-2026-060a" in errors[0]
        assert "WOT-2026-060b" in errors[0]
        assert "Desincronizacion" in errors[0]

    def test_mutation_sync_passes_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MUTATION: sincronizar las dos superficies -> gate pasa."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        same_ticket = "WOT-2026-060a"
        self._write_turn(collab, same_ticket)
        self._write_supervisor_state(runtime, same_ticket)

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            runtime / "supervisor_state.json",
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert errors == []

    def test_negative_control_no_turn_no_supervisor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CONTROL NEGATIVO: sin TURN ni supervisor_state -> gate verde."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller, "_SUPERVISOR_STATE_PATH", tmp_path / "missing.json"
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert errors == []

    def test_only_turn_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Solo TURN.md presente (sin supervisor_state) -> gate verde."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)

        self._write_turn(collab, "WOT-2026-060a")
        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller, "_SUPERVISOR_STATE_PATH", tmp_path / "missing.json"
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert errors == []

    def test_only_supervisor_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Solo supervisor_state presente (sin TURN.md) -> gate verde."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        self._write_supervisor_state(runtime, "WOT-2026-060a")
        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            runtime / "supervisor_state.json",
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert errors == []

    def test_turn_null_plan_id_skips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """TURN.md con Plan ID=null/N/A -> skip, no false positivo."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        # TURN.md sin **Plan ID** legtimo
        (collab / "TURN.md").write_text(
            "# TURNO ACTUAL\n\n**Ultima actualizacion:** 2026-10-01\n",
            encoding="utf-8",
        )
        self._write_supervisor_state(runtime, "WOT-2026-060a")

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            runtime / "supervisor_state.json",
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert errors == []

    def test_supervisor_null_ticket_skips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """supervisor_state con active_ticket=null -> skip."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        self._write_turn(collab, "WOT-2026-060a")
        sup_path = runtime / "supervisor_state.json"
        sup_path.write_text(
            json.dumps({"active_ticket": None, "last_processed_sequence": 1}),
            encoding="utf-8",
        )

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            runtime / "supervisor_state.json",
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert errors == []

    def test_discrepancy_naming_surface_and_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Diagnostico nombra la superficie (TURN.md) y el campo (Plan ID vs active_ticket)."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        self._write_turn(collab, "TICKET_X")
        self._write_supervisor_state(runtime, "TICKET_Y")

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(
            agent_controller,
            "_SUPERVISOR_STATE_PATH",
            runtime / "supervisor_state.json",
        )

        errors = agent_controller._check_turn_supervisor_sync()
        assert len(errors) == 1
        # El diagnostic nomina las dos superficies y los valores de los tickets
        assert "TURN.md" in errors[0]
        assert "supervisor_state.json" in errors[0]
        assert "TICKET_X" in errors[0]
        assert "TICKET_Y" in errors[0]

    def test_supervisor_state_top_level_list_does_not_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hallazgo del Revisor (b46c860, retroactiva): JSON valido con forma
        no-dict (lista) hacia que sup_data.get() lanzara AttributeError sin
        capturar. MUTATION: quitar el isinstance guard reintroduce el crash."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        self._write_turn(collab, "WOT-2026-060a")
        sup_path = runtime / "supervisor_state.json"
        sup_path.write_text("[]", encoding="utf-8")

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(agent_controller, "_SUPERVISOR_STATE_PATH", sup_path)

        errors = agent_controller._check_turn_supervisor_sync()
        assert errors == []

    def test_supervisor_state_non_string_active_ticket_does_not_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hallazgo del Revisor (b46c860, retroactiva): active_ticket entero
        hacia que .strip() lanzara AttributeError sin capturar."""
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        runtime = tmp_path / ".agent" / "runtime"
        runtime.mkdir(parents=True)

        self._write_turn(collab, "WOT-2026-060a")
        sup_path = runtime / "supervisor_state.json"
        sup_path.write_text(
            json.dumps({"active_ticket": 42}, ensure_ascii=False), encoding="utf-8"
        )

        monkeypatch.setattr(agent_controller, "TURN_FILE", collab / "TURN.md")
        monkeypatch.setattr(agent_controller, "_SUPERVISOR_STATE_PATH", sup_path)

        errors = agent_controller._check_turn_supervisor_sync()
        assert len(errors) == 1
        assert "WOT-2026-060a" in errors[0]
        assert "42" in errors[0]


class TestWot2026074b:
    """Pruebas de retirada de hooks y compatibilidad de --strict (WOT-2026-074b)."""

    @staticmethod
    def _missing_hook_modules(source: str, hooks_dir: Path) -> list[str]:
        """Detecta imports de hooks que no tienen modulo local correspondiente."""
        modules: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "hooks":
                    candidates = [alias.name for alias in node.names]
                elif node.module.startswith("hooks."):
                    candidates = [node.module.split(".")[1]]
                else:
                    candidates = []
                modules.update(candidates)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("hooks."):
                        modules.add(alias.name.split(".")[1])
        return sorted(
            module for module in modules if not (hooks_dir / f"{module}.py").exists()
        )

    def test_h1_01_ast_finds_missing_hooks_in_nested_imports(self, tmp_path: Path):
        """El detector recorre imports anidados y respeta modulos existentes."""
        hooks_dir = tmp_path / "hooks"
        hooks_dir.mkdir()
        (hooks_dir / "existing.py").write_text("", encoding="utf-8")

        synthetic = """
try:
    from hooks import missing_from, missing_alias as alias
    from hooks.missing_sub import symbol
    import hooks.missing_import as import_alias, hooks.missing_other
    from hooks import existing
except ImportError:
    pass
"""
        assert self._missing_hook_modules(synthetic, hooks_dir) == [
            "missing_alias",
            "missing_from",
            "missing_import",
            "missing_other",
            "missing_sub",
        ]
        controller_source = Path(agent_controller.__file__).read_text(encoding="utf-8")
        real_hooks_dir = PROJECT_ROOT / ".agent" / "hooks"
        assert self._missing_hook_modules(controller_source, real_hooks_dir) == []

    def test_h1_02_removed_hooks_and_strict_parameter_are_absent(self):
        """El modulo retirado y strict_mode ya no forman parte del controller."""
        for name in (
            "HOOKS_AVAILABLE",
            "hook_registry",
            "_run_pre_action_hooks",
            "_check_completion_verification",
        ):
            assert not hasattr(agent_controller, name)
        assert (
            "strict_mode"
            not in inspect.signature(agent_controller.determine_next_action).parameters
        )
        assert (
            "strict_mode"
            not in inspect.signature(agent_controller._handle_main_action).parameters
        )
        assert (
            "pre_action_type"
            not in agent_controller.determine_next_action.__code__.co_varnames
        )

    def test_h1_03_base_routing_actions_remain_identical(self, monkeypatch):
        """La tabla de acciones conserva los resultados literales de la base."""
        plan = "**ID:** WOT-2026-074b\n**Tipo:** IMPLEMENTATION\n**Estado:** APPROVED\n"

        def fake_read(path):
            return plan if str(path).endswith("work_plan.md") else self.log_content

        monkeypatch.setattr(agent_controller, "read_file", fake_read)
        monkeypatch.setattr(
            agent_controller, "_inject_graph_context", lambda value: value
        )
        monkeypatch.setattr(
            agent_controller, "run_quality_gates", lambda **kwargs: {"passed": False}
        )
        monkeypatch.setattr(agent_controller, "update_log_status", lambda *args: True)

        self.log_content = "**Estado:** READY_FOR_REVIEW\n"
        assert determine_next_action(skip_gates=True) == {
            "role": "MANAGER",
            "context_file": ".manager_rules",
            "workflow_file": ".agent/workflows/manager_workflow.md",
            "instruction": "Builder completo WOT-2026-074b. Revisa el trabajo.",
            "plan_id": "WOT-2026-074b",
            "plan_status": "APPROVED",
            "log_status": "READY_FOR_REVIEW",
            "action_type": "REVIEW_WORK",
            "plan_type": "IMPLEMENTATION",
        }
        assert determine_next_action(skip_gates=False) == {
            "plan_type": "IMPLEMENTATION",
            "role": "BUILDER",
            "context_file": "",
            "workflow_file": "",
            "instruction": (
                "PLAN WOT-2026-074b AUTO-REJECTED: Quality Gates fallaron. "
                "Corrige errores de linter o tests antes de marcar como listo."
            ),
            "plan_id": "WOT-2026-074b",
            "plan_status": "APPROVED",
            "log_status": "AUTO-REJECTED",
            "action_type": "FIX_QUALITY_ISSUES",
        }
        self.log_content = "**Estado:** IN_PROGRESS\n"
        assert determine_next_action(skip_gates=False) == {
            "role": "BUILDER",
            "context_file": ".builder_rules",
            "workflow_file": ".agent/workflows/builder_workflow.md",
            "instruction": "Plan WOT-2026-074b aprobado. Implementa segun work_plan.md",
            "plan_id": "WOT-2026-074b",
            "plan_status": "APPROVED",
            "log_status": "IN_PROGRESS",
            "action_type": "IMPLEMENT",
            "plan_type": "IMPLEMENTATION",
        }

    @staticmethod
    def _run_controller(root: Path, *args: str) -> subprocess.CompletedProcess:
        """Ejecuta el controller real sobre un destino temporal aislado."""
        env = os.environ.copy()
        env["AGENT_PROJECT_ROOT"] = str(root)
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(PROJECT_ROOT / ".agent" / "agent_controller.py"),
                *args,
                "--project-root",
                str(root),
            ],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    @staticmethod
    def _normalise_root(output: str, root: Path) -> str:
        """Normaliza solo la ruta temporal que el controller puede publicar."""
        return output.replace(str(root.resolve()), "<PROJECT_ROOT>")

    @staticmethod
    def _seed_validate_root(root: Path, invalid: bool) -> None:
        """Crea el mismo estado inicial de validacion en una ruta dada."""
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        (root / ".git").mkdir()
        if invalid:
            collab = root / ".agent" / "collaboration"
            collab.mkdir(parents=True)
            (collab / "work_plan.md").write_text(
                "**ID:** WOT-2026-074b\n**Estado:** INVALID\n", encoding="utf-8"
            )

    def test_h1_04_action_strict_warns_without_changing_result(self, tmp_path: Path):
        """--strict no altera la accion principal ni su salida JSON."""
        warning = (
            "[WARN] --strict no tiene efecto y esta en retirada; quitalo de la orden."
        )

        action_plain_root = tmp_path / "action-plain"
        action_strict_root = tmp_path / "action-strict"
        action_plain_root.mkdir()
        action_strict_root.mkdir()
        plain = self._run_controller(action_plain_root, "--json")
        strict = self._run_controller(action_strict_root, "--json", "--strict")
        assert plain.returncode == 0
        assert '"action_type": "MANUAL_INTERVENTION"' in plain.stdout
        assert strict.returncode == plain.returncode
        assert self._normalise_root(
            strict.stdout, action_strict_root
        ) == self._normalise_root(plain.stdout, action_plain_root)
        assert warning not in plain.stderr
        assert strict.stderr.count(warning) == 1

    @pytest.mark.parametrize("invalid, expected_rc", [(False, 0), (True, 1)])
    def test_h1_04_validate_strict_warns_without_changing_result(
        self, tmp_path: Path, invalid: bool, expected_rc: int
    ):
        """--validate --json conserva rc y stdout tras resetear la misma ruta."""
        warning = (
            "[WARN] --strict no tiene efecto y esta en retirada; quitalo de la orden."
        )
        root = tmp_path / ("validate-invalid" if invalid else "validate-valid")
        self._seed_validate_root(root, invalid)
        plain = self._run_controller(root, "--validate", "--json")
        self._seed_validate_root(root, invalid)
        strict = self._run_controller(root, "--validate", "--json", "--strict")
        assert plain.returncode == expected_rc
        assert strict.returncode == expected_rc
        assert strict.stdout == plain.stdout
        assert warning not in plain.stderr
        assert strict.stderr.count(warning) == 1

    def test_h1_04_code_only_strict_warns_before_guard(self, monkeypatch, capsys):
        """El aviso aparece antes del guard code-only sin tocar el motor."""
        warning = (
            "[WARN] --strict no tiene efecto y esta en retirada; quitalo de la orden."
        )
        monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
        monkeypatch.setattr(agent_controller, "is_motor_code_only", lambda: True)
        monkeypatch.setattr(
            sys, "argv", ["agent_controller.py", "--mark-ready", "--strict"]
        )
        ensure_mock = MagicMock(
            side_effect=AssertionError("_ensure_runtime_dirs called")
        )
        bus_mock = MagicMock(side_effect=AssertionError("_get_event_bus called"))
        monkeypatch.setattr(agent_controller, "_ensure_runtime_dirs", ensure_mock)
        monkeypatch.setattr(agent_controller, "_get_event_bus", bus_mock)

        exit_code = agent_controller.main()
        captured = capsys.readouterr()
        assert exit_code == 1
        assert captured.out == ""
        assert captured.err.count(warning) == 1
        ensure_mock.assert_not_called()
        bus_mock.assert_not_called()

    def test_h1_04_help_strict_exits_before_warning(self, tmp_path: Path):
        """--help --strict conserva la salida de ayuda sin emitir el aviso."""
        warning = (
            "[WARN] --strict no tiene efecto y esta en retirada; quitalo de la orden."
        )
        root = tmp_path / "help"
        root.mkdir()
        result = self._run_controller(root, "--help", "--strict")
        assert result.returncode == 0
        assert warning not in result.stderr

    def test_h1_05_texts_describe_strict_as_deprecated(self, capsys):
        """Ayuda, docstring, panel y CHANGELOG reflejan la retirada."""
        help_line = next(
            line
            for line in agent_controller.HELP_TEXT.splitlines()
            if "--strict" in line
        )
        doc_line = next(
            line for line in agent_controller.__doc__.splitlines() if "--strict" in line
        )
        for line in (help_line, doc_line):
            assert "no tiene efecto" in line
            assert "en retirada" in line
            assert "Modo estricto (bloquea si falla)" not in line
            assert "Run strict validation mode." not in line
        assert "Modo estricto (bloquea si falla)" not in agent_controller.__doc__
        assert "Run strict validation mode." not in agent_controller.HELP_TEXT

        agent_controller.print_human_readable(
            {
                "role": "BUILDER",
                "plan_id": "WOT-2026-074b",
                "plan_status": "APPROVED",
                "log_status": "IN_PROGRESS",
                "instruction": "Continua.",
                "action_type": "IMPLEMENT",
            }
        )
        output = capsys.readouterr().out
        assert "COMANDOS" in output
        assert "--strict" not in output

        changelog = (PROJECT_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        section = changelog.split("# 2026-12-23 - WOT-2026-074b:", 1)[1]
        section = section.split("\n# ", 1)[0]
        deprecated = section.split("### Deprecated", 1)[1]
        assert "### Removed" in section
        assert "--strict" in deprecated


class TestArchivedCommitLanding100c:
    """WOT-2026-100c: validate blocks only an archived lost commit."""

    @staticmethod
    def _repo(path: Path) -> Path:
        """Create a real repository with a pushed ``origin/main`` base."""
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
        subprocess.run(
            ["git", "-C", str(path), "config", "user.email", "t@t"], check=True
        )
        subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
        (path / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-qm", "base"], check=True)
        bare = path.parent / f"{path.name}-origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        subprocess.run(
            ["git", "-C", str(path), "remote", "add", "origin", str(bare)], check=True
        )
        subprocess.run(
            ["git", "-C", str(path), "push", "-q", "-u", "origin", "main"],
            check=True,
        )
        return path

    @staticmethod
    def _commit(repo: Path, name: str, message: str, push: bool) -> str:
        """Create a code commit and optionally publish it to ``origin/main``."""
        (repo / name).write_text(name + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", name], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", message], check=True)
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if push:
            subprocess.run(
                ["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "fetch", "-q", "origin"], check=True
            )
        return sha

    @staticmethod
    def _wire_validate(tmp_path: Path, monkeypatch, plan_id: str, archive_text: str):
        """Wire validate to temporary repos and neutralize unrelated collaborators."""
        motor = TestArchivedCommitLanding100c._repo(tmp_path / "motor")
        dest = TestArchivedCommitLanding100c._repo(tmp_path / "dest")
        collab = dest / ".agent" / "collaboration"
        archive = collab / "_archive"
        archive.mkdir(parents=True, exist_ok=True)
        (archive / "backlog_done.md").write_text(archive_text, encoding="utf-8")
        plan = dest / "work_plan.md"
        plan.write_text(f"# Plan\n\n- **ID:** {plan_id}\n", encoding="utf-8")
        log = dest / "execution_log.md"
        log.write_text("**Estado:** APPROVED\n", encoding="utf-8")
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
        monkeypatch.setattr(agent_controller, "WORK_PLAN", plan)
        monkeypatch.setattr(agent_controller, "EXEC_LOG", log)
        monkeypatch.setattr(agent_controller, "get_collab_dir", lambda: collab)
        monkeypatch.setattr(agent_controller, "validate_state_files", lambda: {})
        monkeypatch.setattr(
            agent_controller,
            "read_file",
            lambda path: (
                plan.read_text(encoding="utf-8")
                if path == plan
                else log.read_text(encoding="utf-8")
            ),
        )
        monkeypatch.setattr(agent_controller, "get_status", lambda *_args: "APPROVED")
        monkeypatch.setattr(
            agent_controller, "_collect_deliverable_type_warnings", lambda _content: {}
        )
        monkeypatch.setattr(
            agent_controller, "_check_scope_for_validate", lambda *_args: ([], [])
        )
        monkeypatch.setattr(agent_controller, "_check_bus_drift", lambda *_args: [])
        monkeypatch.setattr(
            agent_controller,
            "_check_invariants",
            lambda *_args: {"errors": [], "warnings": []},
        )
        monkeypatch.setattr(
            agent_controller,
            "_validate_contract_gap_coherence",
            lambda _content: ([], []),
        )
        monkeypatch.setattr(
            agent_controller, "_check_bootstrap_mismatch", lambda *_args: []
        )
        monkeypatch.setattr(agent_controller, "_check_turn_supervisor_sync", lambda: [])
        monkeypatch.setattr(
            agent_controller, "AGENTS_CONFIG_PATH", tmp_path / "missing.json"
        )
        flt = type(
            "Flt",
            (),
            {
                "flt_paths_not_versionable": staticmethod(
                    lambda _content: {"status": "OK"}
                ),
                "gate_errors": staticmethod(lambda _result: []),
                "format_summary": staticmethod(lambda _result: ""),
            },
        )()
        monkeypatch.setitem(sys.modules, "scripts.check_flt_versionable", flt)
        prose = type(
            "Prose",
            (),
            {"validate_ticket_prose": staticmethod(lambda *_args: {"warnings": []})},
        )()
        monkeypatch.setitem(sys.modules, "scripts.validate_ticket_prose", prose)
        return motor, dest, collab, plan

    @pytest.mark.parametrize(
        "kind", ["lost", "subject", "pending", "warn", "published"]
    )
    def test_validate_archived_commit_verdicts(
        self, tmp_path, monkeypatch, kind, capsys
    ) -> None:
        """Validate returns one error only for lost or subject-only evidence."""
        plan_id = "WOT-2026-100c"
        motor, _dest, _collab, _plan = self._wire_validate(
            tmp_path, monkeypatch, plan_id, ""
        )
        if kind == "lost":
            subprocess.run(
                ["git", "-C", str(motor), "checkout", "-qb", "lost"], check=True
            )
            sha = self._commit(motor, "lost.py", "lost", False)
            subprocess.run(
                ["git", "-C", str(motor), "checkout", "-q", "main"], check=True
            )
            subprocess.run(
                ["git", "-C", str(motor), "branch", "-qD", "lost"], check=True
            )
        elif kind == "subject":
            subprocess.run(
                ["git", "-C", str(motor), "checkout", "-qb", "lost"], check=True
            )
            sha = self._commit(motor, "old.py", "old", False)
            subprocess.run(
                ["git", "-C", str(motor), "checkout", "-q", "main"], check=True
            )
            landed_sha = self._commit(motor, "new.py", f"{plan_id} landed", True)
            subprocess.run(
                ["git", "-C", str(motor), "branch", "-qD", "lost"], check=True
            )
        elif kind == "pending":
            sha = self._commit(motor, "pending.py", "pending", False)
        elif kind == "warn":
            sha = "deadbeefcafe"
        else:
            sha = self._commit(motor, "published.py", "published", True)
        archive = agent_controller.get_collab_dir() / "_archive" / "backlog_done.md"
        archive.write_text(
            f"| A | {plan_id} | deliverable_type: code | completed | commit:{sha} |\n",
            encoding="utf-8",
        )
        rc = agent_controller._handle_validate(json_output=True, no_heal=True)
        assert rc == (1 if kind in {"lost", "subject"} else 0)
        payload = json.loads(capsys.readouterr().out)
        if kind in {"lost", "subject"}:
            assert len(payload["errors"]["archived_commit"]) == 1
            assert sha in payload["errors"]["archived_commit"][0]
            assert [key for key, values in payload["errors"].items() if values] == [
                "archived_commit"
            ]
            if kind == "subject":
                assert "landed" in payload["errors"]["archived_commit"][0]
                assert landed_sha in payload["errors"]["archived_commit"][0]
        elif kind == "warn":
            assert "archived_commit" not in payload["errors"]
            assert sha in payload["warnings"]["archived_commit"][0]
        else:
            assert "archived_commit" not in payload["errors"]
            assert "archived_commit" not in payload["warnings"]

    def test_validate_uses_destination_root_per_pair(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        """A commit published only in the destination passes its own root audit."""
        motor, dest, collab, _plan = self._wire_validate(
            tmp_path, monkeypatch, "WOT-2026-100d", ""
        )
        sha = self._commit(dest, "dest.py", "destination", True)
        (collab / "_archive" / "backlog_done.md").write_text(
            f"| A | WOT-2026-100d | deliverable_type: code | completed | commit:{sha} |\n",
            encoding="utf-8",
        )
        assert motor != dest
        assert agent_controller._handle_validate(json_output=True, no_heal=True) == 0
        payload = json.loads(capsys.readouterr().out)
        assert "archived_commit" not in payload["errors"]
        assert "archived_commit" not in payload["warnings"]

    @pytest.mark.parametrize("broken_name", ["parse_archived_commits", "audit"])
    def test_validate_reports_import_or_audit_failure(
        self, tmp_path, monkeypatch, broken_name, capsys
    ) -> None:
        """A parser or audit failure is a named validate error, never silent."""
        motor, _dest, collab, _plan = self._wire_validate(
            tmp_path, monkeypatch, "WOT-2026-100e", ""
        )
        sha = self._commit(motor, "published.py", "published", True)
        (collab / "_archive" / "backlog_done.md").write_text(
            f"| A | WOT-2026-100e | deliverable_type: code | completed | commit:{sha} |\n",
            encoding="utf-8",
        )
        import scripts.check_backlog_commits_landed as landed

        monkeypatch.setattr(
            landed,
            broken_name,
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                ValueError(f"bad {broken_name}")
            ),
        )
        assert agent_controller._handle_validate(json_output=True, no_heal=True) == 1
        payload = json.loads(capsys.readouterr().out)
        assert len(payload["errors"]["archived_commit"]) == 1
        assert "ValueError" in payload["errors"]["archived_commit"][0]
        assert f"bad {broken_name}" in payload["errors"]["archived_commit"][0]

    def test_validate_skips_import_when_archive_absent_or_id_absent(
        self, tmp_path, monkeypatch
    ) -> None:
        """Cheap exits happen before importing the audit script or touching Git."""
        _motor, _dest, collab, plan = self._wire_validate(
            tmp_path, monkeypatch, "WOT-2026-100f", ""
        )
        archive = collab / "_archive" / "backlog_done.md"
        archive.unlink()
        monkeypatch.setitem(sys.modules, "scripts.check_backlog_commits_landed", None)
        assert agent_controller._check_archived_commit_landing(
            plan.read_text(encoding="utf-8")
        ) == (
            [],
            [],
        )
        archive.write_text(
            "| A | WOT-2026-100c | completed | commit:abc1234 |\n",
            encoding="utf-8",
        )
        assert agent_controller._check_archived_commit_landing(
            plan.read_text(encoding="utf-8")
        ) == ([], [])
        archive.write_text(
            "| A | WOT-2026-100f | completed | commit:abc1234 |\n",
            encoding="utf-8",
        )
        errors, warnings = agent_controller._check_archived_commit_landing(
            plan.read_text(encoding="utf-8")
        )
        assert errors and "ModuleNotFoundError" in errors[0]
        assert warnings == []
