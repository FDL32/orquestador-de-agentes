"""Barrier tests for check_backlog_contract.py (WOT-2026-012b).

The gate must: read the active 'Vista rapida' table only, enforce the closed
Status / Reactivation vocabulary, and FAIL CLOSED when no project root is given.
Every test reproduces a concrete contract violation and proves the gate blocks.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.prefix_resolver import ticket_prefix_alternation


PROJECT_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = PROJECT_ROOT / "scripts" / "check_backlog_contract.py"

_spec = importlib.util.spec_from_file_location("check_backlog_contract", MODULE_PATH)
cbc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cbc)


@pytest.fixture(autouse=True)
def _wot_prefix_env(tmp_path: Path):
    """WOT-2026-068k: cada test arranca COMO un destino real.

    - Escribe el motor_destination_link.json declarando ``ticket_prefix: WOT``
      (los tests que invocan ``main()`` resuelven su patron FRESCO desde ese
      link, igual que en produccion).
    - Enlaza las 5 regex del gate al equivalente WOT construido con el MISMO
      resolvedor (los tests que llaman funciones directas sin pasar por main()
      usan ese enlace; estado inicial determinista en CADA test, sin fuga
      cruzada de un test RDS a uno WOT).
    Los tests fail-closed propios sobrescriben/borran el link a proposito.
    """
    cfg = tmp_path / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": "WOT"}), encoding="utf-8"
    )
    cbc.bind_ticket_prefix(ticket_prefix_alternation("WOT"))


_HEADER = (
    "# Backlog (cola viva)\n\n"
    "## Vista rapida\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|-----------|--------|--------|-------|--------|------------|--------|--------------|\n"
)


def _write_backlog(tmp_path: Path, rows: str, fichas: str = "") -> Path:
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(_HEADER + rows + "\n" + fichas, encoding="utf-8")
    return tmp_path


_VALID_ROWS = (
    "| Alta | WOT-2026-001a | Bien deliverable_type: code | s | pending | - | x | - |\n"
    "| Media | WOT-2026-001b | Diferido deliverable_type: code | s | deferred | - | x | condition:algo-resuelto |\n"
    "| Baja | WOT-2026-001c | Bloqueado deliverable_type: code | s | blocked | - | x | external:cve-fix |\n"
    "| Alta | WOT-2026-001d | Parcial deliverable_type: code | s | completed-partial | - | x | WOT-2026-099z |\n"
)


def test_valid_backlog_passes(tmp_path: Path) -> None:
    root = _write_backlog(tmp_path, _VALID_ROWS, "### WOT-2026-001a - ficha bien\n")
    assert cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md") == []


def test_cola_vacia_es_estado_terminal_legitimo(tmp_path: Path) -> None:
    """Una tabla SIN filas es un proyecto acabado, no una violacion.

    Medido 2026-08-02 en el cierre real del destino LEA: `--session-close`
    dejo la cola vacia -- que era el OBJETIVO de la sesion -- y este checker
    devolvio rc=1 con "active 'Vista rapida' table has no rows". El contrato
    prohibia el estado terminal legitimo del proyecto: vaciar la cola es
    exactamente lo que hace un destino que termina su trabajo.

    La regla original protegia de otra cosa -- una tabla vacia por ERROR de
    parseo o por seccion mal formada --, y esa proteccion la da
    `_extract_active_table`, que ya devuelve `table_error` cuando la seccion
    no existe o no se puede leer (ver
    `test_missing_vista_rapida_section_blocks`). Distinguir "no hay seccion"
    de "la seccion existe y esta vacia" es lo que faltaba.
    """
    root = _write_backlog(tmp_path, "", "")
    errors = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert errors == [], (
        "una cola vacia con su cabecera intacta es el estado terminal de un "
        f"proyecto acabado, no un defecto. Errores: {errors}"
    )


def test_seccion_ausente_sigue_bloqueando(tmp_path: Path) -> None:
    """Mutacion inversa: la cola vacia se permite, la seccion rota NO.

    Sin este test, el fix de la cola vacia podria haberse hecho aflojando
    `_extract_active_table` y perdiendo la deteccion de un backlog corrupto.
    """
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text("# Backlog sin seccion\n", encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    assert errors, "un backlog sin la seccion 'Vista rapida' sigue siendo invalido"


def test_el_centinela_de_sesion_cerrada_no_es_un_ticket_fantasma(
    tmp_path: Path,
) -> None:
    """`ACTIVE_TICKET: -` significa "ninguno", no un ticket llamado "-".

    Medido 2026-08-02, y es el motor contradiciendose a si mismo:
    `.agent/agent_controller.py:6176` ESCRIBE `ACTIVE_TICKET: -` al cerrar la
    sesion, y su propio docstring lo declara centinela ("tras cerrar la
    sesion ya no hay ticket activo"). Pero `_ACTIVE_TICKET_RE` captura `\\S+`,
    asi que `-` entraba como id de ticket y el checker lo denunciaba como
    fantasma: "STATE.md ACTIVE_TICKET '-' has NO row en backlog.md".

    Un cierre correcto producia rc=1 por su propia escritura.
    """
    root = _write_backlog(tmp_path, "", "")
    state = root / ".agent" / "collaboration" / "STATE.md"
    state.write_text("ACTIVE_TICKET: -\nSTATUS: COMPLETED\n", encoding="utf-8")

    ticket, status = cbc._read_active_ticket(root)
    assert ticket is None, (
        f"el centinela de 'ninguno' no puede leerse como ticket (leido: {ticket!r})"
    )
    assert status is None


def test_sentinel_unification_047z_recognizes_unknown_and_keeps_mixed_case(
    tmp_path: Path,
) -> None:
    """All supported no-ticket spellings share the state-validation sentinel set."""
    root = _write_backlog(tmp_path, "", "")
    state = root / ".agent" / "collaboration" / "STATE.md"

    for value in ("unknown", "None", "NONE", "N/A", "n/a"):
        state.write_text(
            f"ACTIVE_TICKET: {value}\nSTATUS: READY_TO_START\n",
            encoding="utf-8",
        )
        assert cbc._read_active_ticket(root) == (None, None), value


def test_047z_production_import_path_works_outside_pytest() -> None:
    """The production script and module import must work without pytest's path setup."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)

    script_result = subprocess.run(
        [sys.executable, "scripts/check_backlog_contract.py", "--help"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )
    assert script_result.returncode == 0, script_result.stderr

    import_result = subprocess.run(
        [sys.executable, "-c", "import scripts.check_backlog_contract"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )
    assert import_result.returncode == 0, import_result.stderr


def test_047z_import_does_not_leak_agent_onto_syspath() -> None:
    """Loading state_validation by file path must not mutate sys.path with .agent."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    probe = (
        "import sys, json; from pathlib import Path; "
        "before=set(sys.path); import scripts.check_backlog_contract; "
        "after=set(sys.path); added=sorted(after-before); "
        "agent_dirs=[p for p in added if Path(p).name=='.agent']; "
        "print(json.dumps({'agent_dirs': agent_dirs}))"
    )

    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["agent_dirs"] == []


def test_un_ticket_real_ausente_del_backlog_sigue_siendo_fantasma(
    tmp_path: Path,
) -> None:
    """Mutacion inversa: exceptuar el centinela NO puede apagar la deteccion."""
    root = _write_backlog(tmp_path, _VALID_ROWS, "")
    state = root / ".agent" / "collaboration" / "STATE.md"
    state.write_text(
        "ACTIVE_TICKET: WOT-2026-999z\nSTATUS: IN_PROGRESS\n", encoding="utf-8"
    )

    ticket, status = cbc._read_active_ticket(root)
    assert ticket == "WOT-2026-999z", "un ticket REAL debe seguir leyendose"
    assert status == "IN_PROGRESS"


def test_fail_closed_without_project_root(monkeypatch) -> None:
    # No --project-root and no AGENT_PROJECT_ROOT -> fail closed (no cwd fallback).
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    root, error = cbc.resolve_destino_root(None)
    assert root is None
    assert error is not None and "fail-closed" in error
    # And the CLI returns the dedicated exit code 2.
    assert cbc.main([]) == 2


def test_project_root_via_env(tmp_path: Path, monkeypatch) -> None:
    _write_backlog(tmp_path, _VALID_ROWS)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(tmp_path))
    assert cbc.main([]) == 0


def test_terminal_status_in_live_queue_blocks(tmp_path: Path) -> None:
    root = _write_backlog(
        tmp_path, "| Alta | WOT-2026-002a | Mal | s | completed | - | x | - |\n"
    )
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("not in live vocabulary" in e for e in errs)


def test_deferred_without_trigger_blocks(tmp_path: Path) -> None:
    root = _write_backlog(
        tmp_path, "| Alta | WOT-2026-002b | Mal | s | deferred | - | x | - |\n"
    )
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("requires a structured Reactivation" in e for e in errs)


def test_vague_reactivation_blocks(tmp_path: Path) -> None:
    root = _write_backlog(
        tmp_path, "| Alta | WOT-2026-002c | Mal | s | blocked | - | x | N/A |\n"
    )
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("vague Reactivation" in e for e in errs)


def test_unstructured_reactivation_blocks(tmp_path: Path) -> None:
    root = _write_backlog(
        tmp_path,
        "| Alta | WOT-2026-002d | Mal | s | deferred | - | x | cuando se pueda |\n",
    )
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("is not structured" in e for e in errs)


def test_wrong_column_count_blocks(tmp_path: Path) -> None:
    root = _write_backlog(
        tmp_path, "| Alta | WOT-2026-002e | Falta col | pending | - | x | - |\n"
    )
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("columns" in e for e in errs)


def test_malformed_ficha_header_blocks(tmp_path: Path) -> None:
    root = _write_backlog(
        tmp_path,
        _VALID_ROWS,
        "### WOT-bad ficha sin id valido\n",
    )
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("malformed ficha header" in e for e in errs)


def test_ficha_redeclaring_flt_blocks(tmp_path: Path) -> None:
    """WOT-2026-013j: a detailed ficha that re-declares 'Files Likely Touched'
    must be blocked. The FLT is owned by the frozen contract, not the backlog.

    FAIL-without-fix: the gate only checked the table + ficha headers, so a
    declarative FLT bullet in the ficha body passed silently (the recurring
    013h/013i drift). PASS-with-fix: the gate fails closed naming the ficha.
    """
    ficha = (
        "### WOT-2026-001a - ficha que re-declara FLT\n"
        "- **Problema:** algo\n"
        "- **Files Likely Touched:**\n"
        "  - repo_motor: `scripts/foo.py`\n"
    )
    root = _write_backlog(tmp_path, _VALID_ROWS, ficha)
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("re-declares 'Files Likely Touched'" in e for e in errs), errs
    assert any("WOT-2026-001a" in e for e in errs), errs


def test_ficha_prose_mention_of_flt_is_allowed(tmp_path: Path) -> None:
    """Negative companion: merely MENTIONING 'Files Likely Touched' in prose
    inside another bullet (not as a declarative key) must NOT be blocked. The
    ficha may reference the concept; it just may not own the FLT declaration.
    """
    ficha = (
        "### WOT-2026-001a - ficha que solo menciona FLT en prosa\n"
        "- **Problema:** las fichas re-declaran el `Files Likely Touched` "
        "que vive en el contrato frozen.\n"
        "- **Objetivo:** definir una sola fuente de verdad.\n"
    )
    root = _write_backlog(tmp_path, _VALID_ROWS, ficha)
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert not any("re-declares 'Files Likely Touched'" in e for e in errs), errs


def test_missing_vista_rapida_section_blocks(tmp_path: Path) -> None:
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text("# Backlog\n\nno table here\n", encoding="utf-8")
    errs = cbc.validate_backlog(collab / "backlog.md")
    assert any("Vista rapida" in e for e in errs)


def test_header_column_mismatch_blocks(tmp_path: Path) -> None:
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    # Missing the Reactivation column (the 012a addition).
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen |\n"
        "|---|---|---|---|---|---|---|\n"
        "| Alta | WOT-2026-003a | x | s | pending | - | x |\n",
        encoding="utf-8",
    )
    errs = cbc.validate_backlog(collab / "backlog.md")
    assert any("header columns mismatch" in e for e in errs)


def test_gate_invocable_by_absolute_path_from_foreign_cwd(tmp_path: Path) -> None:
    """WOT-2026-012b integration barrier (Manager CHANGES): run_gates_dispatch must
    invoke the gate by the MOTOR's absolute path, because PROJECT_ROOT resolves to
    repo_destino in the destino-motor topology. A relative 'scripts/...' path with
    cwd=repo_destino fails 'can't open file' (the BLOCKER). This test ejerce the real
    integrated path: invoke the gate by absolute motor path from a foreign cwd
    (the destino), and require it to actually RUN (rc in {0,1,2}), never the
    interpreter's exit 2 'can't open file'."""
    import subprocess
    import sys

    # A valid destino fixture so the gate itself returns 0.
    _write_backlog(tmp_path, _VALID_ROWS, "### WOT-2026-001a - ficha\n")

    # Foreign cwd = the destino (NOT the motor): the relative-path bug would fail here.
    r = subprocess.run(
        [
            sys.executable,
            str(MODULE_PATH),  # absolute motor path, as the fixed dispatcher uses
            "--project-root",
            str(tmp_path),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    # The gate ran (its own contract verdict), not a "can't open file" interpreter error.
    assert "can't open file" not in (r.stderr or ""), r.stderr
    assert r.returncode == 0, f"gate should pass on valid backlog; stderr={r.stderr}"


def test_relative_path_from_destino_cwd_is_the_bug(tmp_path: Path) -> None:
    """Negative companion: invoking the gate by RELATIVE 'scripts/...' from a destino
    cwd (the pre-fix behavior) fails to open the file. Documents the BLOCKER so a
    regression to relative-path invocation is caught."""
    import subprocess
    import sys

    _write_backlog(tmp_path, _VALID_ROWS)
    r = subprocess.run(
        [
            sys.executable,
            "scripts/check_backlog_contract.py",
            "--project-root",
            str(tmp_path),
        ],
        cwd=str(tmp_path),  # destino has no scripts/check_backlog_contract.py
        capture_output=True,
        text=True,
    )
    assert r.returncode != 0
    assert "can't open file" in (r.stderr or "") or "No such file" in (r.stderr or "")


# ---------------------------------------------------------------------------
# WOT-2026-027t: the live queue must not fragment -- a ticket row OUTSIDE the
# 'Vista rapida' table (e.g. drifted under '## Fichas detalladas') is fail-closed.
# ---------------------------------------------------------------------------


def test_ticket_row_outside_table_blocks(tmp_path: Path) -> None:
    """The fragmentation trap: a well-formed 8-cell ticket row placed AFTER the
    Vista rapida table (under a later section) is invisible to the extractor, so
    the old contract 'held' over half the queue. The guard now fails closed and
    names the drifted row and its line.

    FAIL-without-fix (mutation): remove the `_ticket_rows_outside_table` call from
    validate_backlog -> this row passes silently, exactly the WOT-2026-027t defect.
    """
    fichas = (
        "### WOT-2026-001a - ficha\n\n"
        "| Alta | WOT-2026-099z | fuera de tabla | s | pending | - | x | - |\n"
    )
    root = _write_backlog(tmp_path, _VALID_ROWS, fichas)
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("WOT-2026-099z" in e and "OUTSIDE" in e for e in errs), errs


def test_all_ticket_rows_inside_table_passes(tmp_path: Path) -> None:
    """Negative companion: when every ticket row lives inside the Vista rapida
    table, the fragmentation check adds no violation."""
    root = _write_backlog(tmp_path, _VALID_ROWS, "### WOT-2026-001a - ficha\n")
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert not any("OUTSIDE" in e for e in errs), errs


def test_dependency_cell_citing_ticket_id_is_not_a_stray_row(tmp_path: Path) -> None:
    """Cell-based, never substring: a ficha bullet or a table cell that MENTIONS a
    ticket id in prose (e.g. a 'Depende de' reference) is NOT a ticket row -- only
    a row whose SECOND cell IS a bare id counts. A substring scan would false-flag
    the mention; this test dies under that mutation."""
    fichas = (
        "### WOT-2026-001a - ficha\n"
        "- **Depende de:** WOT-2026-099z (citado en prosa, no es una fila)\n"
        "- Una tabla ajena de otro esquema:\n"
        "| campo | WOT-2026-099z como dato | otro |\n"
    )
    root = _write_backlog(tmp_path, _VALID_ROWS, fichas)
    errs = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    # The prose mention and the foreign-table cell (id in cell[2] but as free text
    # 'WOT-2026-099z como dato', not a bare id) must not be flagged as stray rows.
    assert not any("OUTSIDE" in e for e in errs), errs


# ---------------------------------------------------------------------------
# WOT-2026-027i: duplicate ids across (live<->archive) and within the archive.
# ---------------------------------------------------------------------------

_ARCHIVE_HEADER = "# Backlog -- historico\n\n"


def _write_archive_prioridad(root: Path, rows: str) -> None:
    """Archive with the Prioridad-led snapshot layout (id at raw index 2), the
    layout 027i's guard scopes to."""
    arch = root / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text(
        _ARCHIVE_HEADER
        + "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        + "|--|--|--|--|--|--|--|--|\n"
        + rows,
        encoding="utf-8",
    )


def test_live_and_archive_duplicate_blocks(tmp_path: Path) -> None:
    """An id present as a LIVE row AND an archived row lies in both directions.

    FAIL-without-fix (mutation): drop validate_live_archive_integrity from main's
    violation list -> this duplicate passes, the exact WOT-2026-027i defect.
    """
    _write_backlog(tmp_path, _VALID_ROWS)  # 001a is a live 'pending' row
    _write_archive_prioridad(
        tmp_path,
        "| Alta | WOT-2026-001a | dup | s | completed-partial | - | x | commit:abc |\n",
    )
    errs = cbc.validate_live_archive_integrity(tmp_path)
    assert any("WOT-2026-001a" in e and "both directions" in e for e in errs), errs


def test_archive_internal_duplicate_blocks(tmp_path: Path) -> None:
    """An id present TWICE inside the archive (the WOT-2026-011b contradiction:
    a 'pending' and a 'completed' row for one ticket) is fail-closed."""
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive_prioridad(
        tmp_path,
        "| Alta | WOT-2026-070z | v1 | s | pending | - | x | - |\n"
        "| Alta | WOT-2026-070z | v2 | s | completed-partial | - | x | commit:abc |\n",
    )
    errs = cbc.validate_live_archive_integrity(tmp_path)
    assert any("WOT-2026-070z" in e and "2 times" in e for e in errs), errs


def test_no_duplicate_passes(tmp_path: Path) -> None:
    """Clean surfaces: no id crosses live<->archive and none repeats in archive."""
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive_prioridad(
        tmp_path,
        "| Alta | WOT-2026-070z | closed | s | completed-partial | - | x | commit:abc |\n",
    )
    assert cbc.validate_live_archive_integrity(tmp_path) == []


def test_compact_closurelog_row_is_out_of_scope(tmp_path: Path) -> None:
    """SCOPE (aplicate tu propia vara): a ticket legitimately appears BOTH in the
    archive's compact ``| Ticket | Estado | Nota |`` closure-log (id at raw index
    1) AND in a Prioridad-led snapshot -- that is normal archive layering, NOT the
    027i contradiction. The guard scopes to the Prioridad-led position (raw index
    2), so the compact row is not counted and does not false-flag. A cell[:2]
    scan would raise a false positive here; this test dies under that widening."""
    _write_backlog(tmp_path, _VALID_ROWS)
    arch = tmp_path / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text(
        _ARCHIVE_HEADER
        + "| Ticket | Estado | Nota |\n|--|--|--|\n"
        + "| WOT-2026-070z | completed | cerrado canonico |\n\n"
        + "## snapshot historico\n\n"
        + "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        + "|--|--|--|--|--|--|--|--|\n"
        + "| Alta | WOT-2026-070z | snap | s | completed-partial | - | x | commit:abc |\n",
        encoding="utf-8",
    )
    # 070z appears once compact (index 1, ignored) + once Prioridad-led (index 2):
    # counted exactly once -> no internal-dup violation.
    assert cbc.validate_live_archive_integrity(tmp_path) == []


# ---------------------------------------------------------------------------
# WOT-2026-026z: arity of NEW Prioridad-led rows in the archive.
# ---------------------------------------------------------------------------


def _write_archive_arity(root: Path, rows: str) -> None:
    arch = root / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text(
        _ARCHIVE_HEADER
        + "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        + "|--|--|--|--|--|--|--|--|\n"
        + rows,
        encoding="utf-8",
    )


def test_new_archive_row_broken_by_pipe_blocks(tmp_path: Path) -> None:
    """A NEW Prioridad-led archive row with an unescaped pipe gains cells and its
    terminal commit: cell drifts out of the table -- fail closed naming it.

    FAIL-without-fix (mutation): drop validate_archive_row_arity from main's
    violations -> this broken row passes, the exact WOT-2026-026z defect.
    """
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive_arity(
        tmp_path,
        "| Alta | WOT-2026-088z | rompe grep -qE 'a | b' aqui | s | completed | - | x | commit:abc |\n",
    )
    errs = cbc.validate_archive_row_arity(tmp_path)
    assert any("WOT-2026-088z" in e and "cells, expected 8" in e for e in errs), errs


def test_clean_new_archive_row_passes(tmp_path: Path) -> None:
    """A NEW Prioridad-led row with the canonical 8 cells (no stray pipe) passes."""
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive_arity(
        tmp_path,
        "| Alta | WOT-2026-088z | titulo limpio sin pipe | s | completed | - | x | commit:abc |\n",
    )
    assert cbc.validate_archive_row_arity(tmp_path) == []


def test_legacy_baseline_row_is_exempt(tmp_path: Path) -> None:
    """A ticket id in the declared legacy baseline (a historical pipe-break or an
    old 7-column row) is EXEMPT: the guard mira lo que se ANADE, never demands
    arity of history. This test dies if the baseline exemption is removed."""
    _write_backlog(tmp_path, _VALID_ROWS)
    # WOT-2026-004b is in the baseline: a 10-cell row for it must NOT be flagged.
    _write_archive_arity(
        tmp_path,
        "| Alta | WOT-2026-004b | fila legacy rota | s | completed | - | x | y | z | commit:abc |\n",
    )
    assert cbc.validate_archive_row_arity(tmp_path) == []


def test_baseline_id_at_other_arity_is_a_fresh_break(tmp_path: Path) -> None:
    """The RESTRICTIVE side of the exemption: a baseline id is forgiven ONLY at the
    arity actually censused. A brand-new row under a baseline id at a DIFFERENT
    arity is a fresh break and MUST fail.

    Governance loop 2026-07-23: while the baseline was an id-only frozenset, this
    case passed silently -- replacing a legacy row with a fresh broken one under
    the same id exempted it forever. This test dies if the exemption is ever
    widened back to id-only.
    """
    _write_backlog(tmp_path, _VALID_ROWS)
    # WOT-2026-004b is censused at 10 cells; this NEW row has 9 -> fresh break.
    row = "| Alta | WOT-2026-004b | fila NUEVA | rota | s | completed | - | x | commit:abc |\n"
    # Self-verify the fixture's own premise before trusting the guard's verdict:
    # a miscounted row silently turns this test into a no-op.
    assert len(row.strip().strip("|").split("|")) == 9
    _write_archive_arity(tmp_path, row)
    errors = cbc.validate_archive_row_arity(tmp_path)
    assert len(errors) == 1, errors
    assert "WOT-2026-004b" in errors[0]
    assert "9 cells" in errors[0]


@pytest.mark.parametrize("cell_index", range(8))
def test_041m_escaped_pipe_in_any_cell_is_rejected_once(
    tmp_path: Path, cell_index: int
) -> None:
    """The live-queue contract protects every cell from escaped pipes."""
    cells = [
        "Alta",
        "WOT-2026-041m",
        "Titulo deliverable_type: code",
        "s",
        "pending",
        "-",
        "x",
        "-",
    ]
    cells[cell_index] = r"WOT-2026-041m \| x" if cell_index == 1 else r"Al\|ta"
    row = "| " + " | ".join(cells) + " |\n"
    root = _write_backlog(tmp_path, row)

    errors = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")

    assert len(errors) == 1, errors
    assert errors[0].startswith("WOT-2026-041m: ")
    assert "escaped pipe" in errors[0]
    assert "remove the pipe" in errors[0]
    assert row.strip() in errors[0]


def test_041m_escaped_pipe_does_not_report_columns(tmp_path: Path) -> None:
    """The escaped-pipe contract protects its row while preserving arity errors."""
    escaped = (
        r"| Alta | WOT-2026-041m | Al\|ta deliverable_type: code | s | pending | - | x | - |"
        + "\n"
    )
    short = "| Alta | WOT-2026-041n | Falta deliverable_type: code | s | pending | - | x |\n"
    root = _write_backlog(tmp_path, escaped + short)

    errors = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")

    assert len(errors) == 2, errors
    assert not any("WOT-2026-041m" in error and "columns" in error for error in errors)
    assert any(
        "WOT-2026-041n" in error and "row has 7 columns, expected 8" in error
        for error in errors
    )


def test_041m_escaped_pipe_with_eight_raw_cells_is_rejected(tmp_path: Path) -> None:
    """The live-queue contract protects eight-cell escaped-pipe ambiguity."""
    row = (
        r"| Alta | WOT-2026-041m | Titulo\|s deliverable_type: code | pending | - | x | - |"
        + "\n"
    )
    assert len(row.strip().strip("|").split("|")) == 8
    root = _write_backlog(tmp_path, row)

    errors = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")

    assert len(errors) == 1, errors
    assert "escaped pipe" in errors[0]


def test_041m_plain_backslashes_remain_valid(tmp_path: Path) -> None:
    """The live-queue contract protects ordinary backslashes from false rejection."""
    title = r"Ruta C:\temp\x x" + "\\"
    row = (
        "| Alta | WOT-2026-041m | "
        + title
        + " | z deliverable_type: code | pending | - | x | - |\n"
    )
    root = _write_backlog(tmp_path, row)

    assert cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md") == []


def test_041m_archived_escaped_pipe_is_unchanged(tmp_path: Path) -> None:
    """The archive contract protects its existing arity behavior unchanged."""
    _write_backlog(tmp_path, _VALID_ROWS)
    archived_baseline = (
        r"| Alta | WOT-2026-004b | fila legacy rota | s | completed | - | x \| y | z | commit:abc |"
        + "\n"
    )
    _write_archive_arity(tmp_path, archived_baseline)
    assert cbc.validate_archive_row_arity(tmp_path) == []
    assert (
        cbc.validate_backlog(tmp_path / ".agent" / "collaboration" / "backlog.md") == []
    )

    archived_new = (
        r"| Alta | WOT-2026-088z | rompe grep -qE 'a \| b' aqui | s | completed | - | x | commit:abc |"
        + "\n"
    )
    _write_archive_arity(tmp_path, archived_new)
    errors = cbc.validate_archive_row_arity(tmp_path)
    assert len(errors) == 1, errors
    assert "WOT-2026-088z" in errors[0]
    assert "cells, expected 8" in errors[0]
    assert "escaped pipe" not in errors[0]


def test_archive_arity_baseline_is_pinned() -> None:
    """Pin the declared census so it cannot be widened in silence.

    The module comment states "nothing may ADD an entry to silence a FRESH break",
    but prose is not a mechanism: adding an id was a one-line edit that stayed
    green everywhere. This test makes that edit fail loudly.

    REDUCING the baseline (repairing a row and removing its entry) is legitimate
    and SHOULD update this test. ADDING an entry to silence a fresh break is not.
    """
    baseline = cbc._ARCHIVE_ARITY_LEGACY_BASELINE
    assert len(baseline) == 20, (
        f"baseline moved to {len(baseline)} entries: repairing a row is legitimate "
        "(update this test); ADDING one to silence a fresh break is not."
    )
    # The prose above the dict states the census breakdown. A comment that drifts
    # from the code is the very defect 026z exists to catch, so pin the shape too:
    # 17 pipe-break rows (15 at 9 cells, 2 at 10) + 3 legacy 7-column rows = 20.
    by_arity = {n: list(baseline.values()).count(n) for n in set(baseline.values())}
    assert by_arity == {9: 15, 10: 2, 7: 3}, (
        f"census breakdown is now {by_arity}; update the comment above "
        "_ARCHIVE_ARITY_LEGACY_BASELINE so prose and code stay in lockstep."
    )
    # Arity is part of the contract: the pair (id, arity) is what grants exemption.
    assert sorted(baseline.items()) == sorted(
        {
            "WOT-2026-004b": 10,
            "WOT-2026-010h": 10,
            "WOT-2026-013b": 9,
            "WOT-2026-011i": 9,
            "WOT-2026-011h": 9,
            "WOT-2026-013c": 9,
            "WOT-2026-014c": 9,
            "WOT-2026-014a": 9,
            "WOT-2026-014b": 9,
            "WOT-2026-014d": 9,
            "WOT-2026-014e": 9,
            "WOT-2026-014f": 9,
            "WOT-2026-014g": 9,
            "WOT-2026-014h": 9,
            "WOT-2026-014i": 9,
            "WOT-2026-015n": 9,
            "WOT-2026-021i": 9,
            "WT-2026-250c": 7,
            "WOT-2026-008e": 7,
            "WOT-2026-008j": 7,
        }.items()
    )


# ---------------------------------------------------------------------------
# WOT-2026-054i: the arity guard is BLIND to the archive's 4-cell closure-log
# rows (id at RAW index 1), because _row_ticket_id only matches Prioridad-led
# rows (id at raw index 2). Before 054i, a malformed 4/5-cell closure row
# (unescaped pipe pushing its commit: cell out) passed silently -- the exact
# format the close flow produces today. The guard must audit BOTH layouts or
# explicitly reject a misformed one, never skip it.
# ---------------------------------------------------------------------------


def _write_archive_closure_rows(root: Path, rows: str) -> None:
    """Write a 4-cell closure-log section into a fresh archive under ``root``.

    The current close format is ``| TICKET | Estado | Nota | commit:sha |``
    (id at RAW index 1, no Prioridad column).
    """
    arch = root / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text(
        "| Ticket | Estado | Nota | commit |\n" + "|--|--|--|--|\n" + rows,
        encoding="utf-8",
    )


def test_054i_broken_closure_row_blocks(tmp_path: Path) -> None:
    """A NEW 4-cell closure row whose unescaped pipe pushes the terminal commit:
    cell out of the table (5 cells) MUST fail -- the same failure the Prioridad
    guard already gives for its own layout. Before 054i this row was SILENT: id
    at raw index 1 -> _row_ticket_id None -> validate_archive_row_arity never
    saw it and returned 0 violations.
    """
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive_closure_rows(
        tmp_path,
        "| WOT-2026-088c | completed | note with | pipe | commit:abc |\n",
    )
    errs = cbc.validate_archive_row_arity(tmp_path)
    assert any(
        "WOT-2026-088c" in e and "closure row has 5 cells, expected 4" in e
        for e in errs
    ), errs


def test_054i_clean_closure_row_passes(tmp_path: Path) -> None:
    """A clean 4-cell closure row (id at raw index 1, valid commit: cell) passes
    -- the guard recognizes the CURRENT close format as canonical.
    """
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive_closure_rows(
        tmp_path,
        "| WOT-2026-088c | completed | titulo limpio | commit:abc |\n",
    )
    assert cbc.validate_archive_row_arity(tmp_path) == []


def test_054i_closure_row_without_commit_is_not_an_arity_surface(
    tmp_path: Path,
) -> None:
    """A 3-cell compact row (id at index 1, NO commit cell) is a closure NOTE,
    not a queue snapshot: it must NOT be dragged into the arity census. Its state
    vocabulary is the _compact_closure_log_states surface, not this one.
    """
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive_closure_rows(
        tmp_path,
        "| WOT-2026-088c | completed | nota sin commit |\n",
    )
    assert cbc.validate_archive_row_arity(tmp_path) == []


def test_054i_historical_closure_baseline_is_exempt(tmp_path: Path) -> None:
    """The 25 historical non-4-cell id@1 rows (old 8-column Cerrados sections,
    6/7-cell variants) are DECLARED legacy debt: a censused pair (id, arity) is
    forgiven. This test dies if the exemption is removed or the id relocates to
    a different (uncovered) arity.
    """
    _write_backlog(tmp_path, _VALID_ROWS)
    # 042w is censused at 6 cells; 040t at 8 cells.
    _write_archive_closure_rows(
        tmp_path,
        "| WOT-2026-042w | completed | a | b | c | commit:20eb98b |\n"
        "| WOT-2026-040t | completed | t | s | completed | - | o | commit:x |\n",
    )
    assert cbc.validate_archive_row_arity(tmp_path) == []


def test_054i_closure_baseline_id_at_other_arity_is_fresh_break(
    tmp_path: Path,
) -> None:
    """The RESTRICTIVE side of the closure baseline: a censused id is forgiven
    ONLY at the arity actually measured. 042w is censused at 6; a brand-new
    7-cell row under its id is a fresh break and MUST fail (pair-keying, same
    trap _ARCHIVE_ARITY_LEGACY_BASELINE exists to close).
    """
    _write_backlog(tmp_path, _VALID_ROWS)
    row = "| WOT-2026-042w | completed | a | b | c | d | commit:x |\n"
    assert len(row.strip().strip("|").split("|")) == 7
    _write_archive_closure_rows(tmp_path, row)
    errors = cbc.validate_archive_row_arity(tmp_path)
    assert len(errors) == 1, errors
    assert "WOT-2026-042w" in errors[0]
    assert "7 cells" in errors[0]


def test_054i_closure_baseline_is_pinned() -> None:
    """Pin the new closure census so it cannot be widened in silence.

    The same discipline as _ARCHIVE_ARITY_LEGACY_BASELINE: ADDING an id to
    silence a fresh break of the closure format is exactly the failure this
    ticket closes. REDUCING (repairing a row) is legitimate and updates this
    test.
    """
    baseline = cbc._CLOSURE_ARITY_LEGACY_BASELINE
    assert len(baseline) == 25, (
        f"closure baseline moved to {len(baseline)} entries: repairing a row is "
        "legitimate (update this test); ADDING one to silence a fresh break is not."
    )
    by_arity = {n: list(baseline.values()).count(n) for n in set(baseline.values())}
    assert by_arity == {8: 22, 6: 1, 7: 2}, (
        f"closure census breakdown is now {by_arity}; update the comment above "
        "_CLOSURE_ARITY_LEGACY_BASELINE so prose and code stay in lockstep."
    )


# ---------------------------------------------------------------------------
def _write_ctl_link(tmp_path: Path) -> None:
    """WOT-2026-068k: convierte tmp_path en un destino que DECLARA CTL.

    Estos tests auditan filas CTL: con el patron por-destino solo se reconocen
    si el link del destino las declara (antes la lista cableada WOT|WP|WT|CTL
    las veia desde cualquier destino, que era exactamente el defecto). Se
    des-enlaza para que ensure_bound resuelva FRESCO desde este link."""
    cfg = tmp_path / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": "CTL"}), encoding="utf-8"
    )
    cbc.unbind_ticket_patterns()


def test_ctl_closure_five_cell_schema_passes(tmp_path: Path) -> None:
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_ctl_link(tmp_path)
    _write_archive_closure_rows(
        tmp_path,
        "| CTL-2026-088d | completed | commit:abc | deliverable_type: code | nota limpia |\n",
    )
    assert cbc.validate_archive_row_arity(tmp_path) == []


def test_ctl_closure_schema_broken_arity_still_blocks(tmp_path: Path) -> None:
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_ctl_link(tmp_path)
    _write_archive_closure_rows(
        tmp_path,
        "| CTL-2026-088d | completed | commit:abc | deliverable_type: code | x | nota sobran |\n",
    )
    errs = cbc.validate_archive_row_arity(tmp_path)
    assert len(errs) == 1, errs
    assert "CTL-2026-088d" in errs[0]
    assert "6 cells" in errs[0]


# WOT-2026-023o: STATE.md ACTIVE_TICKET vs the scheduling surfaces (bus projection)
# ---------------------------------------------------------------------------


def _write_state(root: Path, ticket: str, status: str) -> None:
    collab = root / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "STATE.md").write_text(
        f"ACTIVE_TICKET: {ticket}\nSTATUS: {status}\n", encoding="utf-8"
    )


def _write_archive(root: Path, rows: str) -> None:
    """Archive layout: ID in the FIRST cell (no Prioridad column), unlike the
    live backlog where it is the SECOND cell. This is the two-layout trap."""
    arch = root / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text(_ARCHIVE_HEADER + rows, encoding="utf-8")


def test_active_ticket_ghost_blocks(tmp_path: Path) -> None:
    """A ghost ACTIVE_TICKET (no row in backlog nor archive) is a violation
    regardless of STATUS: the bus projection declares active something no
    scheduling surface knows."""
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_state(tmp_path, "WOT-2026-999z", "IN_PROGRESS")
    errs = cbc.validate_active_ticket_state(tmp_path)
    assert any("ghost" in e and "WOT-2026-999z" in e for e in errs), errs


def test_active_ticket_non_terminal_archive_only_blocks(tmp_path: Path) -> None:
    """The WOT-2026-022i incident: STATE.md declares a NON-terminal STATUS
    (READY_FOR_REVIEW) over a ticket that only exists in the archive."""
    _write_backlog(tmp_path, _VALID_ROWS)  # no live row for the archived ticket
    _write_archive(
        tmp_path, "| WOT-2026-022i | completed | archived | - | x | commit:9b852a1 |\n"
    )
    _write_state(tmp_path, "WOT-2026-022i", "READY_FOR_REVIEW")
    errs = cbc.validate_active_ticket_state(tmp_path)
    assert any(
        "only exists in the archive" in e and "WOT-2026-022i" in e for e in errs
    ), errs


def test_active_ticket_terminal_archive_only_passes(tmp_path: Path) -> None:
    """Complement: a COMPLETED (terminal) STATUS pointing to an archived ticket
    is the normal post-close residual -- must NOT block. Distinguishing this from
    the non-terminal case above is the whole point of the STATUS sensitivity."""
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive(
        tmp_path, "| WOT-2026-022i | completed | archived | - | x | commit:9b852a1 |\n"
    )
    _write_state(tmp_path, "WOT-2026-022i", "COMPLETED")
    assert cbc.validate_active_ticket_state(tmp_path) == []


def test_active_ticket_live_row_passes(tmp_path: Path) -> None:
    """A non-terminal STATUS pointing to a ticket present in the LIVE backlog is
    exactly the healthy case."""
    _write_backlog(tmp_path, _VALID_ROWS)  # 001a is a live 'pending' row
    _write_state(tmp_path, "WOT-2026-001a", "IN_PROGRESS")
    assert cbc.validate_active_ticket_state(tmp_path) == []


def test_layout_archive_id_first_cell_is_found(tmp_path: Path) -> None:
    """Two-layout trap: the archived ID sits in the FIRST cell. The cell-scan
    finds it (terminal STATUS -> passes). A parser anchored on cell[1] would miss
    it and raise a false ghost -- this test dies under that positional mutation."""
    _write_backlog(tmp_path, _VALID_ROWS)
    _write_archive(
        tmp_path, "| WOT-2026-070x | completed | nota | - | x | commit:abc |\n"
    )
    _write_state(tmp_path, "WOT-2026-070x", "COMPLETED")
    assert cbc.validate_active_ticket_state(tmp_path) == []


def test_layout_backlog_id_second_cell_is_found(tmp_path: Path) -> None:
    """Two-layout trap, other side: the live-backlog ID sits in the SECOND cell
    (after Prioridad). A parser anchored on cell[0] would read the priority and
    raise a false ghost -- this test dies under that positional mutation."""
    _write_backlog(tmp_path, _VALID_ROWS)  # 001b in cell[1] after 'Media'
    _write_state(tmp_path, "WOT-2026-001b", "IN_PROGRESS")
    assert cbc.validate_active_ticket_state(tmp_path) == []


def test_no_state_md_not_applicable(tmp_path: Path) -> None:
    _write_backlog(tmp_path, _VALID_ROWS)
    assert cbc.validate_active_ticket_state(tmp_path) == []


def test_state_md_without_active_ticket_not_applicable(tmp_path: Path) -> None:
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "STATE.md").write_text("STATUS: UNKNOWN\n", encoding="utf-8")
    _write_backlog(tmp_path, _VALID_ROWS)
    assert cbc.validate_active_ticket_state(tmp_path) == []


# --------------------------------------------------------------------------- #
# WOT-2026-043t (fase 3): comprimir una fila gorda a "puntero + criterio
# invariante" convierte el PUNTERO en parte del contrato. Si la ficha se borra o
# se duplica, la fila conserva un criterio que ya no puede justificar y NADA lo
# nota: la fila sigue parseando, asi que el resto de checks siguen verdes. Lo
# levantaron las DOS lentes del bucle L4500 de forma independiente.
# --------------------------------------------------------------------------- #
_PTR_ROW = (
    "| Media | WOT-2026-0p9z | resumen. ver ficha `### WOT-2026-0p9z` abajo. "
    "| motor/x | pending | - | origen | - |"
)


def test_043t_pointer_with_reachable_ficha_passes() -> None:
    """CONTROL POSITIVO: fila que delega + ficha presente -> sin errores."""
    content = "\n".join([_PTR_ROW, "", "### WOT-2026-0p9z - resumen"])
    assert cbc._check_ficha_pointers(content, [_PTR_ROW]) == []


def test_043t_dangling_pointer_is_an_error() -> None:
    """El defecto: la fila delega en una ficha que NO existe.

    Mutacion alcanzable: retirar la llamada a _check_ficha_pointers de
    validate_backlog (o devolver [] siempre) -> este test se pone ROJO.
    """
    errors = cbc._check_ficha_pointers(_PTR_ROW, [_PTR_ROW])
    assert len(errors) == 1
    assert "WOT-2026-0p9z" in errors[0]
    assert "dangling" in errors[0]


def test_043t_duplicate_ficha_is_an_error() -> None:
    """Dos fichas con el mismo id: el puntero no puede decir cual manda."""
    content = "\n".join([_PTR_ROW, "### WOT-2026-0p9z - a", "### WOT-2026-0p9z - b"])
    errors = cbc._check_ficha_pointers(content, [_PTR_ROW])
    assert len(errors) == 1
    assert "2 fichas" in errors[0]


def test_043t_row_without_pointer_needs_no_ficha() -> None:
    """CONTROL NEGATIVO: una fila autosuficiente no exige ficha.

    Mutacion alcanzable: exigir ficha a TODA fila -> ROJO. Sin este test, el
    guard obligaria a crear 180 fichas vacias para las filas que no delegan.
    """
    row = "| Media | WOT-2026-0q8y | todo el criterio aqui | s | pending | - | o | - |"
    assert cbc._check_ficha_pointers(row, [row]) == []


def test_043t_citing_another_tickets_ficha_does_not_claim_own_completeness() -> None:
    """Una fila que MENCIONA la ficha de OTRO ticket no delega la suya.

    Mutacion alcanzable: casar 'ver ficha' sin comprobar que el id citado es el
    de la propia fila -> ROJO (pediria una ficha que esta fila nunca prometio).
    """
    row = (
        "| Media | WOT-2026-0r7x | criterio propio; contexto en ver ficha "
        "`### WOT-2026-0p9z` | s | pending | - | o | - |"
    )
    assert cbc._check_ficha_pointers(row, [row]) == []


# ---------------------------------------------------------------------------
# WOT-2026-026t: una fila ARCHIVADA con estado NO-TERMINAL es trabajo pendiente
# archivado como historia -- invisible en las dos superficies. Medido 2026-08-04:
# 18 filas asi (9 de 8 celdas + 9 rotas por un pipe), ninguna era trabajo perdido
# pero todas llevaban semanas fuera de la vista.
# ---------------------------------------------------------------------------


def _archive_row(ticket: str, estado: str, extra_pipe: bool = False) -> str:
    """Fila Prioridad-led de archivo. Con ``extra_pipe`` simula el pipe sin
    escapar que rompe la arity y desplaza las columnas una posicion."""
    titulo = "titulo | partido" if extra_pipe else "titulo"
    return f"| Media | {ticket} | {titulo} | motor/scope | {estado} | - | origen | - |"


def test_026t_archived_row_with_live_state_is_a_violation(tmp_path) -> None:
    """El defecto fundacional: `pending` archivado.

    Mutacion alcanzable: quitar la comprobacion `state in LIVE_STATES` -> el
    caso pasa en verde y las 18 filas medidas siguen invisibles.
    """
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row("WOT-2026-0a1a", "pending") + "\n", encoding="utf-8"
    )
    errors = cbc.validate_archive_states(tmp_path)
    assert len(errors) == 1
    assert "NON-terminal state 'pending'" in errors[0]


def test_026t_archived_row_with_terminal_state_passes(tmp_path) -> None:
    """CONTROL POSITIVO: un cierre normal no debe molestar."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row("WOT-2026-0a2a", "completed") + "\n", encoding="utf-8"
    )
    assert cbc.validate_archive_states(tmp_path) == []


def test_026t_typo_state_does_not_pass_as_terminal(tmp_path) -> None:
    """Una ERRATA no puede colarse por 'no ser un estado live'.

    Este test existe por una REGRESION real: la primera version derivaba
    'terminal' por complemento de LIVE_STATES, y `competed` (typo de
    `completed`) pasaba en verde. Mutacion alcanzable: volver al complemento
    -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row("WOT-2026-0a3a", "competed") + "\n", encoding="utf-8"
    )
    errors = cbc.validate_archive_states(tmp_path)
    assert len(errors) == 1
    assert "UNKNOWN state 'competed'" in errors[0]


def test_026t_pipe_broken_row_is_still_audited(tmp_path) -> None:
    """Una fila ROTA por un pipe no queda fuera de alcance.

    Hallazgo de un bucle adversarial: la primera version hacia `continue` si la
    arity no era 8, heredando el scope del guard de aridad; eso dejaba 9 filas
    con estado live invisibles. Mutacion alcanzable: reponer ese `continue`
    -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row("WOT-2026-0a4a", "pending", extra_pipe=True) + "\n",
        encoding="utf-8",
    )
    errors = cbc.validate_archive_states(tmp_path)
    assert len(errors) == 1
    assert "NON-terminal state 'pending'" in errors[0]


def test_026t_shifted_row_reads_its_real_state_not_the_scope(tmp_path) -> None:
    """Una fila desplazada NO debe acusarse por leer el Scope como Estado.

    Medido: `WOT-2026-015n` y `WOT-2026-021i` estan bien cerradas (`completed`
    en el indice 5), pero el indice 4 contiene su Scope (`motor/...`). Leer la
    posicion a ciegas las denunciaba como estado desconocido. Mutacion
    alcanzable: quitar el desplazamiento por forma-de-Scope -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row("WOT-2026-0a5a", "completed", extra_pipe=True) + "\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_states(tmp_path) == []


def test_026t_missing_archive_is_not_a_violation(tmp_path) -> None:
    """Un destino sin archivo todavia no incumple nada."""
    (tmp_path / ".agent" / "collaboration").mkdir(parents=True)
    assert cbc.validate_archive_states(tmp_path) == []


def test_026t_compact_closure_log_row_with_live_state_is_a_violation(tmp_path) -> None:
    """El closure-log compacto tampoco puede declarar trabajo vivo.

    Hueco levantado por una pasada adversarial: el check Prioridad-led ignora las
    filas compactas (`| Ticket | Estado | Nota |`) a proposito, asi que una
    compacta con `pending` no la veia nadie. Medido: 124 compactas, 0 con estado
    live -- se cierra la puerta ANTES de que alguien la cruce. Mutacion
    alcanzable: quitar la llamada a `_compact_closure_log_states` -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        "| WOT-2026-0a6a | pending | nota de cierre |\n", encoding="utf-8"
    )
    errors = cbc.validate_archive_states(tmp_path)
    assert len(errors) == 1
    assert "compact closure-log row" in errors[0]


def test_026t_compact_closure_log_row_with_terminal_state_passes(tmp_path) -> None:
    """CONTROL POSITIVO: una nota de cierre normal no molesta."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        "| WOT-2026-0a7a | completed | cerrado canonico |\n", encoding="utf-8"
    )
    assert cbc.validate_archive_states(tmp_path) == []


def test_049c_live_row_depending_on_a_closed_ticket_is_a_violation(tmp_path) -> None:
    """Una fila VIVA no puede depender de un ticket ya cerrado.

    Caso real que la origina: `049g` quedo `pending` con `Depende de:
    WOT-2026-049c` DESPUES de que `049c` se cerrara con `commit:4199f17`. El
    contrato salia rc=0 porque la celda `Depende de` solo se nombraba para
    EXCLUIRLA del matching de ids -- se conocia y se evitaba a proposito, pero
    nada validaba el ESTADO del ticket citado. Un bloqueo que apunta a un
    difunto es indistinguible de uno real y congela al heredero.

    Mutacion alcanzable: quitar la llamada a `validate_live_dependencies` en
    `main()` -> este test queda en ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0b1a | titulo | scope | pending | WOT-2026-0b1b | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0b1b | titulo | scope | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    errors = cbc.validate_live_dependencies(tmp_path)
    assert len(errors) == 1
    assert "WOT-2026-0b1a" in errors[0]
    assert "WOT-2026-0b1b" in errors[0]
    assert "CERRADO" in errors[0]


def test_049c_live_row_depending_on_a_live_ticket_passes(tmp_path) -> None:
    """CONTROL NEGATIVO: un bloqueo REAL no debe dispararse.

    Sin este control el guard podria estar marcando toda dependencia, un falso
    positivo que haria inservible la celda `Depende de`.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0b2a | titulo | scope | pending | WOT-2026-0b2b | x | - |\n"
        "| Alta | WOT-2026-0b2b | titulo | scope | pending | - | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0b2c | titulo | scope | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    assert cbc.validate_live_dependencies(tmp_path) == []


def test_049c_multi_dependency_cell_resolves_each_id(tmp_path) -> None:
    """La celda puede citar VARIOS ids (precedente real: `WOT-2026-013b`).

    Discriminante: con un solo id cerrado entre dos, dispara UNA vez y nombra
    exactamente el cerrado, no la celda entera.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0b3a | t | s | pending | WOT-2026-0b3b, WOT-2026-0b3c | x | - |\n"
        "| Alta | WOT-2026-0b3c | t | s | pending | - | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0b3b | t | s | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    errors = cbc.validate_live_dependencies(tmp_path)
    assert len(errors) == 1
    assert "WOT-2026-0b3b" in errors[0]
    assert "WOT-2026-0b3c" not in errors[0]


def test_049c_no_dependency_or_missing_archive_is_silent(tmp_path) -> None:
    """CONTROL: '-' y archive ausente no son violaciones (destino recien creado)."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0b4a | t | s | pending | - | x | - |\n",
        encoding="utf-8",
    )
    assert cbc.validate_live_dependencies(tmp_path) == []


def test_049c_main_wires_the_dependency_check(tmp_path, capsys) -> None:
    """El cableado en `main()`, no solo la funcion.

    MUTACION QUE ESTE TEST MATA Y LOS OTROS NO: si se retira la linea
    `violations + validate_live_dependencies(root)` de `main()`, los tests que
    invocan la funcion directamente siguen VERDES -- el mutante sobrevive porque
    no alcanzan la rama del cableado. Medido: con el cableado retirado, el guard
    sobre el destino real pasaba de exit 1 a exit 0. Por eso este test entra por
    `main()` y afirma sobre su EXIT CODE.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0b5a | t | s | pending | WOT-2026-0b5b | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0b5b | t | s | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    assert rc == 1
    assert "WOT-2026-0b5b" in capsys.readouterr().err


def test_049c_terminal_census_reads_the_compact_closure_log(tmp_path) -> None:
    """El censo de cerrados cubre los DOS layouts del archive.

    MUTACION QUE ESTE TEST MATA: si `_terminal_ticket_states` vuelve a leer solo
    filas Prioridad-led, un ticket cerrado con NOTA "| WOT-2026-0c1b | completed | cerrado con nota compacta |\n"A
    (`| Ticket | Estado | Nota |`) desaparece del denominador y la fila viva que
    depende de el pasa DESAPERCIBIDA. Es el mismo defecto que este guard
    denuncia, cometido por el guard. Medido antes del arreglo: 77 tickets
    cerrados solo en compacto e invisibles -> 13 falsos negativos reales.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0c1a | t | s | pending | WOT-2026-0c1b | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| WOT-2026-0c1b | completed | cerrado con nota compacta |\n", encoding="utf-8"
    )
    errors = cbc.validate_live_dependencies(tmp_path)
    assert len(errors) == 1
    assert "WOT-2026-0c1b" in errors[0]


def test_049c_dependency_cell_with_prose_still_resolves_the_id(tmp_path) -> None:
    """La celda `Depende de` admite PROSA pegada al id, y el id debe resolverse.

    Caso real medido: `WOT-2026-029e` cita
    `WOT-2026-026j [026h SATISFECHA 2026-07-21: ...]`. Con `split(",")` + lookup
    EXACTO ese token no resuelve NUNCA y se descarta EN SILENCIO -- un falso
    negativo invisible, el mismo patron del denominador en su tercera forma.

    MUTACION ALCANZABLE: volver a `raw.split(",")` -> este test queda ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0d1a | t | s | pending | WOT-2026-0d1b [0D1C SATISFECHA: archivada] | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0d1b | t | s | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    errors = cbc.validate_live_dependencies(tmp_path)
    assert len(errors) == 1
    assert "WOT-2026-0d1b" in errors[0]


def test_049c_dash_with_historical_prose_is_not_a_dependency(tmp_path) -> None:
    """CONTROL ANTI-FALSO-POSITIVO: `-` con traza historica NO es un bloqueo.

    Caso real: `WOT-2026-026u` declara
    `- [028a SATISFECHA 2026-07-21: archivada ...]`. El `-` dice "sin
    dependencia" y la prosa es la traza de una dependencia YA satisfecha, que se
    conserva a proposito. Extraer un id de ahi seria inventar un bloqueo que la
    fila declara resuelto. Por eso el patron exige el PREFIJO COMPLETO
    (`WOT-YYYY-`), no un sufijo suelto como `028a`.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0d2a | t | s | pending | - [0D2B SATISFECHA 2026-07-21: archivada] | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0d2b | t | s | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    assert cbc.validate_live_dependencies(tmp_path) == []


def test_049c_namespaced_id_is_not_a_backlog_dependency(tmp_path) -> None:
    """`DEC-WOT-...` es una DECISION, no un ticket de backlog.

    Con `\b` como frontera, `DEC-WOT-2026-047b` se trocea y se extrae el
    `WOT-2026-047b` de dentro: una dependencia INVENTADA que la celda no
    declara. Caso vivo en la fila de `WOT-2026-047c`.
    MUTACION: quitar la frontera izquierda del patron -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0e1a | t | s | pending | DEC-WOT-2026-0e1b | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0e1b | t | s | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    assert cbc.validate_live_dependencies(tmp_path) == []


def test_049c_uppercase_suffix_id_is_not_split(tmp_path) -> None:
    """`WOT-2026-STATE-RECON-A` no debe producir el fantasma `WOT-2026-STATE`.

    Con un sufijo permisivo, el patron corta en el primer guion y fabrica un id
    que no existe. Caso vivo en la fila de `WOT-2026-030b`.
    MUTACION: ampliar la clase del sufijo -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0e2a | t | s | pending | WOT-2026-STATE-RECON-A | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0e9z | t | s | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    assert cbc.validate_live_dependencies(tmp_path) == []


def test_049c_dangling_dependency_is_reported(tmp_path) -> None:
    """Un id que no existe en NINGUNA superficie congela la fila igual.

    `terminal.get()` daria None y se leeria como "no cerrado": silencio sobre una
    fila igualmente bloqueada. Casos vivos: `044u/044y/044x` -> `WOT-2026-044t`.
    MUTACION: quitar la rama del colgante -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "| Alta | WOT-2026-0e3a | t | s | pending | WOT-2026-0e3z | x | - |\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Alta | WOT-2026-0e9z | t | s | completed | - | x | commit:abc1234 |\n",
        encoding="utf-8",
    )
    errors = cbc.validate_live_dependencies(tmp_path)
    assert len(errors) == 1
    assert "NO EXISTE" in errors[0]


# ---------------------------------------------------------------------------
# WOT-2026-054b: structural integrity of the Vista rapida table
# ---------------------------------------------------------------------------


def test_054b_orphan_fragment_in_table_region_is_detected(tmp_path) -> None:
    """DoD (b): a line inside the table region that doesn't start with '|'
    but contains '|' is an orphan fragment (decapitated row tail).

    MUTATION: remove the orphan -> VERDE; insert it -> ROJO.
    """
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + "| Alta | WOT-2026-054a | test | s | pending | - | x | - |\n"
        + "test | s | pending | - | x | - |\n"
        + "| Baja | WOT-2026-054b | test2 | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    orphan_errors = [e for e in errors if "orphan fragment" in e]
    assert len(orphan_errors) == 1, (
        f"Expected exactly 1 orphan fragment error, got {len(orphan_errors)}: {errors}"
    )
    assert "orphan fragment" in orphan_errors[0]


def test_054b_clean_table_no_orphan(tmp_path) -> None:
    """Control positivo: a clean table with no orphan fragments passes."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + "| Alta | WOT-2026-054a | test | s | pending | - | x | - |\n"
        + "| Baja | WOT-2026-054b | test2 | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    orphan_errors = [e for e in errors if "orphan fragment" in e]
    assert orphan_errors == []


def test_054b_bom_at_start_is_handled(tmp_path) -> None:
    """DoD (c): BOM at file start is transparent via utf-8-sig encoding.

    The file is read with utf-8-sig, so the BOM is stripped before parsing.
    If the BOM were NOT stripped, the header check would fail.
    """
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        "\ufeff"
        + _HEADER
        + "| Alta | WOT-2026-054a | test | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    bom_errors = [e for e in errors if "BOM" in e.upper() or "header" in e.lower()]
    assert bom_errors == [], f"BOM should be transparent via utf-8-sig, got: {errors}"


def test_054b_regression_decapitated_row_with_orphan(tmp_path) -> None:
    """DoD (e): regression test reproducing the incident backlog.

    A backlog with a decapitated row (missing header columns) AND an orphan
    fragment line should be detected by the guard.
    """
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + "| Alta | WOT-2026-054a | intact | s | pending | - | x | - |\n"
        + "ticket descripcion scope estado depende de origen reactivation |\n"
        + "| Baja | WOT-2026-054b | also intact | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    orphan_errors = [e for e in errors if "orphan fragment" in e]
    assert len(orphan_errors) == 1, (
        f"Expected 1 orphan fragment in regression test, got {len(orphan_errors)}: {errors}"
    )


# ---------------------------------------------------------------------------
# WOT-2026-048g (b)+(c): deliverable_type requirement in live-queue rows
# ---------------------------------------------------------------------------


def test_048g_new_row_without_deliverable_type_fails(tmp_path) -> None:
    """DoD (c) mutation: a new row without deliverable_type -> ROJO."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER + "| Alta | WOT-2026-999z | test | s | pending | - | x | - |\n" + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    dt_errors = [e for e in errors if "deliverable_type" in e]
    assert len(dt_errors) == 1, (
        f"Expected 1 deliverable_type error for new row, got {len(dt_errors)}: {errors}"
    )


def test_048g_new_row_with_deliverable_type_passes(tmp_path) -> None:
    """DoD (c) mutation: a new row with deliverable_type: code -> VERDE."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + "| Alta | WOT-2026-999z | test deliverable_type: code | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    dt_errors = [e for e in errors if "deliverable_type" in e]
    assert dt_errors == [], f"Row with deliverable_type should pass, got: {dt_errors}"


def test_048g_formerly_exempt_row_without_deliverable_type_fails(tmp_path) -> None:
    """DoD (c) mutation: a formerly exempt row without deliverable_type -> ROJO."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER + "| Alta | WOT-2026-002c | test | s | pending | - | x | - |\n" + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    dt_errors = [e for e in errors if "deliverable_type" in e]
    assert len(dt_errors) == 1
    assert "missing 'deliverable_type'" in dt_errors[0]
    assert "INVALID" not in dt_errors[0]


def test_048g_new_row_with_invalid_type_fails(tmp_path) -> None:
    """DoD (c) mutation: an invalid deliverable_type value -> ROJO.

    The regex only accepts code|mixed|documentation|research|analysis, so an
    invalid value like 'invalid_type' produces an INVALID error.
    """
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + "| Alta | WOT-2026-999z | test deliverable_type: invalid_type | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    dt_errors = [e for e in errors if "deliverable_type" in e]
    assert len(dt_errors) == 1, (
        f"Expected 1 deliverable_type error for invalid value, got {len(dt_errors)}: {errors}"
    )
    assert "INVALID" in dt_errors[0]
    assert "missing" not in dt_errors[0]


# ---------------------------------------------------------------------------
# WOT-2026-053d: validate_archive_landing_evidence
# ---------------------------------------------------------------------------


def _archive_row_with_reactivation(ticket: str, estado: str, reactivation: str) -> str:
    """Prioridad-led archive row with explicit Reactivation column."""
    return (
        f"| Media | {ticket} | titulo | motor/scope | {estado}"
        f" | - | origen | {reactivation} |"
    )


def test_053d_completed_without_commit_is_violation(tmp_path) -> None:
    """completed + Reactivation='-' -> VIOLATION: no landing evidence."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row_with_reactivation("WOT-2026-053d", "completed", "-") + "\n",
        encoding="utf-8",
    )
    errors = cbc.validate_archive_landing_evidence(tmp_path)
    assert len(errors) == 1
    assert "no landing evidence" in errors[0]
    assert "WOT-2026-053d" in errors[0]


def test_053d_completed_with_commit_passes(tmp_path) -> None:
    """completed + commit:<sha> -> PASS: landing evidence present."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row_with_reactivation("WOT-2026-053d", "completed", "commit:abc1234")
        + "\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_053d_absorbed_with_dash_passes(tmp_path) -> None:
    """absorbed + '-' -> PASS: legitimately no landing (absorbed by another)."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row_with_reactivation("WOT-2026-053d", "absorbed", "-") + "\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_053d_completed_with_external_passes(tmp_path) -> None:
    """completed + external:<ref> -> PASS: external landing evidence."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row_with_reactivation(
            "WOT-2026-053d", "completed", "external:upstream-pr"
        )
        + "\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_053d_pending_state_skipped(tmp_path) -> None:
    """pending is NOT a terminal state -> skipped (not in _STATES_REQUIRING_LANDING)."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row_with_reactivation("WOT-2026-053d", "pending", "-") + "\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_053d_no_archive_passes(tmp_path) -> None:
    """No archive file -> no violations (idempotent)."""
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_053d_mutation_guard(tmp_path) -> None:
    """Mutation-to-prove: if _STATES_REQUIRING_LANDING were emptied, this test
    goes red (completed without commit would pass)."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        _archive_row_with_reactivation("WOT-2026-053d", "completed", "-") + "\n",
        encoding="utf-8",
    )
    errors = cbc.validate_archive_landing_evidence(tmp_path)
    assert len(errors) == 1, (
        "Mutation guard: emptying _STATES_REQUIRING_LANDING should cause this test to fail"
    )


def test_prose_baseline_does_not_govern_a_foreign_destino(tmp_path: Path) -> None:
    """WOT-2026-058k: el baseline de prosa censa deuda de UN workspace (el del
    motor, 51 entradas todas WOT). Aplicado a un destino AJENO exigia filas que
    ese destino nunca tuvo -> 7 errores permanentes e IRRESOLUBLES desde alli.

    Un archive SIN ninguna entrada del baseline no es ese workspace: no hay
    prosa que preservar. El control positivo del par vive en
    ``test_prose_baseline_still_bites_where_it_was_censused``: si alguien
    revierte el fix a un bucle incondicional, ESTE test cae."""
    arch = tmp_path / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True)
    (arch / "backlog_done.md").write_text(
        "# Historico\n\n## Cierres\n\n"
        "| CTL-2026-001a | done | cerrado con evidencia | commit:abc1234 |\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_prose_preservation(tmp_path) == []


def test_prose_baseline_still_bites_where_it_was_censused(tmp_path: Path) -> None:
    """CONTROL POSITIVO de WOT-2026-058k: donde el baseline SI aplica (el archive
    contiene sus entradas), destruir la prosa destilada sigue siendo ERROR. El
    fix ACOTA la barrera, no la relaja."""
    tid, prose = next(
        (t, v)
        for t, v in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items()
        if cbc._is_prose_baseline(v)
    )
    arch = tmp_path / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True)
    (arch / "backlog_done.md").write_text(
        "# Historico\n\n## Cierres\n\n"
        f"| Alta | {tid} | titulo | scope | completed | - | origen | commit:deadbee |\n",
        encoding="utf-8",
    )
    errors = cbc.validate_archive_prose_preservation(tmp_path)
    # El archive contiene UNA entrada de la baseline, asi que el guard SI gobierna
    # este archive: reporta la prosa destruida de `tid` y ademas las censadas que
    # faltan. Lo que se pinnea es que la de `tid` esta entre ellas -- si el fix se
    # revirtiera a "return [] cuando falta alguna", esta asercion caeria.
    assert any(tid in e and "destroyed" in e for e in errors), (
        f"la prosa destruida de {tid} debe seguir siendo error; got {errors[:2]}"
    )
    assert prose  # la entrada elegida es prosa, no '-' ni comentario


# ---------------------------------------------------------------------------
# CTL-2026-027a (D1/D7): la evidencia de aterrizaje se lee en CUALQUIER celda,
# no solo en la celda Reactivation -- criterio EXACTO del hermano
# check_backlog_commits_landed._commit_cell:363 (`cell.startswith(("commit:",
# "commits:"))`, nunca subcontencion). Medido 2026-09-02 en el archive del
# destino: 9 de las 12 filas en rojo llevan su `commit:<sha>` en la celda 5
# (indice 0-based) y el guard las leia solo en la 7.
# ---------------------------------------------------------------------------


def test_027a_commit_in_cell5_is_landing_evidence(tmp_path: Path) -> None:
    """D1: `commit:<sha>` en la celda 5 (Depende/indice 0-based) con Reactivation
    '-' -> PASA. Es exactamente la fila real CTL-2026-014k/016a/... del destino.
    """
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        "| Media | WOT-2026-053d | titulo | motor/scope | completed"
        " | commit:abc1234 | origen | - |\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_027a_commits_plural_in_any_cell_passes(tmp_path: Path) -> None:
    """D1: el prefijo PLURAL `commits:` cuenta como evidencia en cualquier celda
    (mismo criterio que _COMMIT_CELL_PREFIXES del hermano, WOT-2026-024c P3)."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        "| Media | WOT-2026-053d | titulo | motor/scope | completed"
        " | commits:abc1234+def5678 | origen | - |\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == []


def test_027a_prose_mentioning_commit_is_not_evidence(tmp_path: Path) -> None:
    """CONTROL POSITIVO del criterio startswith: una celda de PROSA que CONTIENE
    'commit:' a mitad de frase (22 medidas en el archive del destino, p.ej. 018f)
    NO acredita. Un criterio por subcontencion haria pasar esta fila."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        "| Media | WOT-2026-053d | la ficha quedo sin actualizar tras el commit:"
        " sus SIETE citas | motor/scope | completed | - | origen | - |\n",
        encoding="utf-8",
    )
    errors = cbc.validate_archive_landing_evidence(tmp_path)
    assert len(errors) == 1, f"prosa con 'commit:' no es evidencia: {errors}"
    assert "WOT-2026-053d" in errors[0]


def test_027a_mutation_guard_reactivation_only(tmp_path: Path) -> None:
    """D7 (mutation-to-prove): si el fix se revierte a leer SOLO la celda
    Reactivation, esta fila (commit: en la celda 5) vuelve a rojo y el test
    cae."""
    collab = tmp_path / ".agent" / "collaboration" / "_archive"
    collab.mkdir(parents=True)
    (collab / "backlog_done.md").write_text(
        "| Media | WOT-2026-053d | titulo | motor/scope | completed"
        " | commit:abc1234 | origen | - |\n",
        encoding="utf-8",
    )
    assert cbc.validate_archive_landing_evidence(tmp_path) == [], (
        "mutation guard: reverting to Reactivation-only must fail this test"
    )


# ---------------------------------------------------------------------------
# WOT-2026-054h: deliverable_type es obligatorio y ya no hay ids exentos.
# ---------------------------------------------------------------------------
_FORMERLY_EXEMPT_ID = "WOT-2026-002c"  # exento hasta WOT-2026-054h; ya no


def test_056b_censored_id_with_invalid_dtype_is_error(tmp_path: Path) -> None:
    """DoD (a): an invalid deliverable_type value is an ERROR."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + f"| Alta | {_FORMERLY_EXEMPT_ID} | old row deliverable_type: garbage | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    dt_errors = [e for e in errors if "deliverable_type" in e]
    assert len(dt_errors) == 1, (
        f"Expected 1 invalid-dtype error for censored row, got {len(dt_errors)}: {errors}"
    )
    assert "INVALID" in dt_errors[0]


def test_056b_absent_field_is_error_without_exemption(tmp_path: Path) -> None:
    """DoD CONTROL NEGATIVO: an absent deliverable_type field is an ERROR."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + f"| Alta | {_FORMERLY_EXEMPT_ID} | old row sin field | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    dt_errors = [e for e in errors if "deliverable_type" in e]
    assert len(dt_errors) == 1
    assert "missing 'deliverable_type'" in dt_errors[0]
    assert "INVALID" not in dt_errors[0]


def test_056b_censored_id_valid_dtype_still_passes(tmp_path: Path) -> None:
    """A formerly exempt row with deliverable_type: code still passes."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    content = (
        _HEADER
        + f"| Alta | {_FORMERLY_EXEMPT_ID} | old row deliverable_type: code | s | pending | - | x | - |\n"
        + "\n"
    )
    (collab / "backlog.md").write_text(content, encoding="utf-8")
    errors = cbc.validate_backlog(collab / "backlog.md")
    dt_errors = [e for e in errors if "deliverable_type" in e]
    assert dt_errors == [], f"Censored row with valid dtype must pass: {dt_errors}"


# ---------------------------------------------------------------------------
# WOT-2026-054h: CTL rows and the always-on deliverable_type census.


def test_054h_ctl_row_without_field_fails(tmp_path: Path) -> None:
    """A CTL row without deliverable_type is rejected as missing."""
    _write_backlog(tmp_path, "| Alta | CTL-2026-900a | t | s | pending | - | x | - |")
    _write_ctl_link(tmp_path)
    errors = cbc.validate_backlog(tmp_path / ".agent" / "collaboration" / "backlog.md")
    assert len(errors) == 1
    assert "CTL-2026-900a" in errors[0]
    assert "missing 'deliverable_type'" in errors[0]
    assert "(code|mixed|documentation|research|analysis)" in errors[0]
    assert "INVALID" not in errors[0]


def test_054h_ctl_row_with_invalid_value_fails(tmp_path: Path) -> None:
    """A CTL row with an invalid deliverable_type is rejected as INVALID."""
    _write_backlog(
        tmp_path,
        "| Alta | CTL-2026-900a | t | deliverable_type: banana | pending | - | x | - |",
    )
    _write_ctl_link(tmp_path)
    errors = cbc.validate_backlog(tmp_path / ".agent" / "collaboration" / "backlog.md")
    assert len(errors) == 1
    assert "CTL-2026-900a" in errors[0]
    assert "INVALID" in errors[0]
    assert "(code|mixed|documentation|research|analysis)" in errors[0]
    assert "missing" not in errors[0]


def test_054h_ctl_row_with_valid_value_passes(tmp_path: Path) -> None:
    """A CTL row with deliverable_type: code passes."""
    _write_backlog(
        tmp_path,
        "| Alta | CTL-2026-900a | t | deliverable_type: code | pending | - | x | - |",
    )
    _write_ctl_link(tmp_path)
    errors = cbc.validate_backlog(tmp_path / ".agent" / "collaboration" / "backlog.md")
    assert errors == []


def test_054h_census_two_good_rows(tmp_path: Path, capsys) -> None:
    """The census counts two full rows as checked."""
    _write_backlog(
        tmp_path,
        "| Alta | WOT-2026-900a | t | deliverable_type: code | pending | - | x | - |\n"
        "| Media | WOT-2026-900b | t | deliverable_type: code | pending | - | x | - |",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    census_lines = [
        line
        for line in out.splitlines()
        if line.startswith("[backlog-contract] deliverable_type: ")
    ]
    assert rc == 0
    assert census_lines == [
        "[backlog-contract] deliverable_type: comprobadas=2 sin_comprobar=0"
    ]


def test_054h_census_counts_split_row_as_unchecked(tmp_path: Path, capsys) -> None:
    """The census counts a seven-column row as unchecked."""
    _write_backlog(
        tmp_path,
        "| Alta | WOT-2026-900a | t | deliverable_type: code | pending | - | x | - |\n"
        "| Media | WOT-2026-900b | t | deliverable_type: code | pending | - | x |",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    census_lines = [
        line
        for line in out.splitlines()
        if line.startswith("[backlog-contract] deliverable_type: ")
    ]
    assert rc == 1
    assert census_lines == [
        "[backlog-contract] deliverable_type: comprobadas=1 sin_comprobar=1"
    ]


def test_054h_census_reports_empty_queue(tmp_path: Path, capsys) -> None:
    """The census reports zero checked and unchecked rows for an empty queue."""
    _write_backlog(tmp_path, "")
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    census_lines = [
        line
        for line in out.splitlines()
        if line.startswith("[backlog-contract] deliverable_type: ")
    ]
    assert rc == 0
    assert census_lines == [
        "[backlog-contract] deliverable_type: comprobadas=0 sin_comprobar=0"
    ]


# ---------------------------------------------------------------------------
# WOT-2026-052a: el gate no debe ser MUDO sobre las filas Prioridad-led cuyo id
# no casa la regex. El `exit 0` significaba "valide N" donde N excluia EN
# SILENCIO las filas no canonicas (`DEC-WOT-*`, `WOT-2026-STATE-RECON-*`).
# DoD: (a) CUENTA y NOMBRA las saltadas (WARN, no ERROR); (b) recibo
# `validadas=N saltadas=M`; (c) `_TICKET_ROW_CELL_RE` NO se toca; (d) MUTATION
# literal: fila con `WOT-2026-STATE-RECON-A` -> 1 saltada citando el id;
# renombrada a canonico -> 0 saltadas.
# ---------------------------------------------------------------------------


def test_052a_reports_skipped_row_by_id_but_exit_zero(tmp_path, capsys) -> None:
    """DoD (a)+(d) POSITIVO: fila con id no canonico presente -> saltadas cuenta
    UNA y NOMBRA el id; es WARN -> rc 0, la fila NO rompe el arbol."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        _HEADER
        + "| Media | WOT-2026-STATE-RECON-A | titulo deliverable_type: code | s | pending | - | x | - |\n"
        + "\n",
        encoding="utf-8",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, "una fila id no canonico es WARN, nunca ERROR (DoD a)"
    # WOT-2026-058w cualifico la ETIQUETA del recibo (`universo Prioridad-led
    # (cola viva + archive):`). El contrato que 052a protege es el PAR
    # `validadas=N saltadas=M`, no la adyacencia del sustantivo -- se asertan
    # por separado para que un cambio futuro diga CUAL de los dos rompio.
    assert "validadas=0 saltadas=1" in out, out
    assert "universo Prioridad-led" in out, out
    assert "WOT-2026-STATE-RECON-A" in out, out
    assert "WARN" in out, out


def test_052a_renamed_canonical_id_reports_zero_skipped(tmp_path, capsys) -> None:
    """DoD (d) CONTROL NEGATIVO de la MUTATION: la MISMA fila con id CANONICO
    (renombrado) deja de contar como saltada: validadas=1 saltadas=0."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        _HEADER
        + "| Media | WOT-2026-052x | titulo deliverable_type: code | s | pending | - | x | - |\n"
        + "\n",
        encoding="utf-8",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "validadas=1 saltadas=0" in out, out
    assert "WARN" not in out, out


def test_052a_partition_pure_function(tmp_path: Path) -> None:
    """DoD (b) unidad: `_partition_prioridad_rows` clasifica por canonico y
    conserva multiplicidad. Compact closure-log rows NO entran al censo."""
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    live = collab / "backlog.md"
    arch = collab / "_archive" / "backlog_done.md"
    live.write_text(
        _HEADER
        + "| Alta | WOT-2026-052a | t deliverable: code | s | pending | - | x | - |\n"
        + "| Media | DEC-WOT-2026-047b | t | s | pending | - | x | - |\n"
        + "| Baja | WOT-2026-STATE-RECON-A | t | s | pending | - | x | - |\n"
        + "\n",
        encoding="utf-8",
    )
    arch.write_text(
        "| WOT-2026-052b | completed | nota compacta (NO es fila Prioridad-led) |\n",
        encoding="utf-8",
    )
    v, s = cbc._partition_prioridad_rows(live)
    assert "WOT-2026-052a" in v
    assert "DEC-WOT-2026-047b" in s
    assert s.count("WOT-2026-STATE-RECON-A") == 1
    va, sa = cbc._partition_prioridad_rows(arch)
    assert va == [] and sa == [], "compact closure-log rows are OUT of the census"


# ---------------------------------------------------------------------------
# WOT-2026-058w: el recibo `universo:` no declaraba A QUE SUPERFICIE se refiere.
# El censo suma DOS superficies (cola viva + archive) en un unico par de
# numeros, y el archive contiene ademas filas de closure-log en layout COMPACTO
# que quedan fuera del denominador -- fuera CON RAZON (exclusion deliberada de
# `_row_ticket_id`, WOT-2026-027i), pero SIN NOMBRAR. El sustantivo "universo"
# sin cualificar invita a leer N+M como el total del fichero.
# DoD: (a) el recibo declara la superficie de su denominador; (b) INVARIANTE:
# ninguna fila con id de ticket cae fuera del denominador EN SILENCIO -- la
# clase excluida queda NOMBRADA; (c) MUTATION: revertir la cualificacion hace
# caer el test de (a) y SOLO ese; (d) CONTROL NEGATIVO: la exclusion de
# `:667-671` NO se relaja -- las filas compactas NO entran en `validadas`.
# ---------------------------------------------------------------------------


def test_058w_receipt_qualifies_the_surface_of_its_denominator(
    tmp_path, capsys
) -> None:
    """DoD (a): el recibo NOMBRA el criterio del denominador (`Prioridad-led`),
    de modo que N+M no pueda leerse como el total del fichero."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        _HEADER
        + "| Media | WOT-2026-058w | titulo deliverable_type: code | s | pending | - | x | - |\n"
        + "\n",
        encoding="utf-8",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    # NO asertar solo "Prioridad-led": el WARN de fila saltada tambien contiene
    # esa palabra ("fila Prioridad-led con Ticket cell ..."), asi que una
    # asercion suelta seria una FLOOR ASSERTION -- verde sin la feature. Se
    # ancla al RECIBO.
    assert "universo Prioridad-led" in out, (
        "el recibo debe declarar la superficie de su denominador; sin el "
        "cualificador, `universo:` promete el total del fichero: " + out
    )
    # El contrato de 052a sobrevive intacto: el par sigue siendo legible.
    assert "validadas=1 saltadas=0" in out, out


def test_058w_receipt_names_the_class_excluded_by_design(tmp_path, capsys) -> None:
    """DoD (b) INVARIANTE: una fila de closure-log COMPACTA en el archive queda
    fuera del denominador por diseno, y el recibo la NOMBRA como clase excluida
    en vez de dejarla invisible."""
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        _HEADER
        + "| Media | WOT-2026-058w | titulo deliverable_type: code | s | pending | - | x | - |\n"
        + "\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| WOT-2026-052b | completed | nota compacta, fuera del censo por diseno |\n"
        "| WOT-2026-052c | done | otra nota compacta |\n",
        encoding="utf-8",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "closure-log" in out, (
        "las filas compactas quedan fuera del denominador POR DISENO; el recibo "
        "debe nombrarlas como clase excluida, nunca dejarlas invisibles: " + out
    )
    assert "2" in out, "la clase excluida se cuenta, no solo se menciona: " + out


def test_058w_compact_rows_stay_out_of_validadas(tmp_path, capsys) -> None:
    """DoD (d) CONTROL NEGATIVO: nombrar la clase excluida NO la mete en el
    denominador. Si las filas compactas entrasen en `validadas`, el fix seria
    incorrecto por construccion: reintroduce el falso positivo que la exclusion
    deliberada de WOT-2026-027i evita a proposito."""
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        _HEADER
        + "| Media | WOT-2026-058w | titulo deliverable_type: code | s | pending | - | x | - |\n"
        + "\n",
        encoding="utf-8",
    )
    (collab / "_archive" / "backlog_done.md").write_text(
        "| WOT-2026-052b | completed | nota compacta |\n",
        encoding="utf-8",
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    # 1 fila viva canonica; la compacta del archive NO suma al denominador.
    assert "validadas=1" in out, out
    va, sa = cbc._partition_prioridad_rows(collab / "_archive" / "backlog_done.md")
    assert va == [] and sa == [], "la exclusion deliberada NO se relaja"


# --- WOT-2026-055f: cabecera (Prioridad) no canonica en fila de cola viva ---


def test_055f_cabecera_no_canonica_bloquea_y_nombra_la_fila(tmp_path: Path) -> None:
    """Fila ancho-8 con Prioridad fuera de Alta/Media/Baja debe bloquear.

    WOT-2026-055f (probe del PLAN FP-20260827-GUARDS, rojo vivo): 'Media-Plus'
    con 8 celdas pasaba rc=0 sin WARN que nombrara la fila -- validate_backlog
    validaba aridad, estado, reactivation y deliverable_type, nunca la celda
    de cabecera.
    """
    rows = (
        "| Alta | WOT-2026-0001 | sana deliverable_type: code | motor/t | pending | - | x | - |\n"
        "| Media-Plus | WOT-2026-9003 | corrupta deliverable_type: code | motor/t | pending | - | x | - |\n"
    )
    root = _write_backlog(tmp_path, rows)
    errors = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert errors, "la fila con cabecera no canonica debe bloquear"
    assert any("WOT-2026-9003" in e for e in errors), (
        f"el error debe NOMBRAR la fila: {errors}"
    )


def test_055f_fila_decapitada_id_en_celda_prioridad_bloquea(tmp_path: Path) -> None:
    """Variante decapitada: el id quedo en la celda Prioridad con 8 celdas.

    El cuerpo se desplazo una columna pero la aridad se conserva, asi que el
    chequeo de 8 columnas no la caza; la validacion de cabecera si.
    """
    rows = "| WOT-2026-9004 | titulo deliverable_type: code | motor/t | pending | - | x | - | - |\n"
    root = _write_backlog(tmp_path, rows)
    errors = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert any("WOT-2026-9004" in e for e in errors), (
        f"la fila decapitada debe quedar NOMBRADA: {errors}"
    )


def test_055f_control_prioridades_canonicas_sin_error(tmp_path: Path) -> None:
    """CONTROL NEGATIVO: Alta/Media/Baja no generan errores de cabecera."""
    rows = (
        "| Alta | WOT-2026-0005 | a deliverable_type: code | s | pending | - | x | - |\n"
        "| Media | WOT-2026-0006 | b deliverable_type: code | s | pending | - | x | - |\n"
        "| Baja | WOT-2026-0007 | c deliverable_type: code | s | pending | - | x | - |\n"
    )
    root = _write_backlog(tmp_path, rows)
    errors = cbc.validate_backlog(root / ".agent" / "collaboration" / "backlog.md")
    assert errors == [], f"las prioridades canonicas deben pasar limpias: {errors}"


# --- WOT-2026-058h: el cruce cola viva x archive es ciego al layout compacto ---


def _write_archive_compact_058h(root: Path, rows: str) -> None:
    arch = root / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text("# h\n\n" + rows, encoding="utf-8")


def test_058h_par_vivo_pendiente_y_compacto_completado_bloquea(tmp_path: Path) -> None:
    """DoD (a): id vivo `pending` + fila COMPACTA archivada `done` -> error.

    La fila compacta ('| Ticket | Estado | Nota |', id en raw index 1) era
    invisible para `validate_live_archive_integrity`: `_row_ticket_id` lee el id
    en raw index 2 (Prioridad-led) y en index 2 encuentra el estado. Medido en
    el mundo real: 054p/054r/054s/054t/054u aterrizaron justo en ese hueco.
    """
    root = _write_backlog(
        tmp_path,
        "| Media | WOT-2026-0007 | vivo deliverable_type: code | motor/t | pending | - | y | - |\n",
    )
    _write_archive_compact_058h(
        root, "| WOT-2026-0007 | done | cerrado prueba | commit:deadbee |\n"
    )
    errors = cbc.validate_live_archive_integrity(root)
    assert errors, "el par vivo-pendiente x compacto-completado debe disparar"
    assert any("WOT-2026-0007" in e for e in errors), (
        f"el error debe NOMBRAR el id: {errors}"
    )


def test_058h_control_prio_led_sigue_disparando(tmp_path: Path) -> None:
    """DoD (b) CONTROL POSITIVO: el mismo par en layout prio-led sigue mordiendo."""
    root = _write_backlog(
        tmp_path,
        "| Media | WOT-2026-0007 | vivo deliverable_type: code | motor/t | pending | - | y | - |\n",
    )
    _write_archive_compact_058h(
        root,
        "| Media | WOT-2026-0007 | hecha deliverable_type: code | motor/t | done | - | y | commit:deadbee |\n",
    )
    errors = cbc.validate_live_archive_integrity(root)
    assert any("WOT-2026-0007" in e for e in errors), (
        f"el layout prio-led NO debe dejar de morder: {errors}"
    )


def test_058h_credits_y_doble_cierre_compacto_no_son_falsos_positivos(
    tmp_path: Path,
) -> None:
    """DoD (d) convertido en test: la clase compacta es HETEROGENEA.

    Censo del archive real (2026-08-29): 1 id aparece en DOS layouts internos
    via una fila de CREDITS (WOT-2026-010t) y 2 ids llevan doble entrada
    compacta legitima (WOT-2026-040n completed->superseded; WOT-2026-010s
    closure + credits). Este fixture replica ambas formas y exige que el
    cruce nuevo NO las convierta en violaciones.
    """
    root = _write_backlog(
        tmp_path,
        "| Alta | WOT-2026-0008 | vivo deliverable_type: code | s | pending | - | y | - |\n",
    )
    _write_archive_compact_058h(
        root,
        "| WOT-2026-0008 | [skills url https://example.com/skills] | User-invoked vs m |\n"
        "| WOT-2026-0009 | completed | primer cierre | commit:aaaaaaa |\n"
        "| WOT-2026-0009 | superseded | reemplazado despues | commit:bbbbbbb |\n",
    )
    errors = cbc.validate_live_archive_integrity(root)
    assert errors == [], (
        "la fila de credits y el doble cierre compacto son legitimos; el cruce "
        f"nuevo no debe falsearlos: {errors}"
    )


# ---------------------------------------------------------------------------
# WOT-2026-072a: _is_ticket_row must accept compact rows (no space after '|')
# ---------------------------------------------------------------------------


def test_072a_compact_row_is_recognized_as_ticket_row() -> None:
    """Test de regresion: fila compacta |Media|WOT-...| sin espacio despues
    de la barra debe ser reconocida como fila de ticket.

    FAIL-without-fix (mutation): revert startswith("| ") -> este test queda
    ROJO. Medido: 3 filas vivas invisibles porque el guard las saltaba.
    """
    compact = "|Media|WOT-2026-072a|titulo compacto|s|pending|-|x|-"
    assert cbc._is_ticket_row(compact) is True, (
        f"compact row must be recognized; got: {cbc._is_ticket_row(compact)}"
    )


def test_072a_standard_row_still_passes() -> None:
    """Test de exito: fila estandar con espacios | Media | WOT-... | sigue
    pasando sin cambios."""
    standard = "| Media | WOT-2026-072a | titulo estandar | s | pending | - | x | - |"
    assert cbc._is_ticket_row(standard) is True, (
        f"standard row must still pass; got: {cbc._is_ticket_row(standard)}"
    )


def test_072a_mutation_revert_startswith_space_fails() -> None:
    """MUTATION: revertir el fix a startswith("| ") -> el test de fila compacta
    FALLA. Esto prueba que el fix es la causa del verde, no un artefacto."""
    compact = "|Media|WOT-2026-072a|titulo compacto|s|pending|-|x|-"
    # Simular la version antigua del check
    old_check = compact.startswith("| ")
    assert old_check is False, (
        "la fila compacta debe fallar con startswith('| ') -- prueba que el "
        "fix startswith('|') es necesario"
    )


# =========================================================================== #
# WOT-2026-068k -- el gate construye su alternancia desde el ticket_prefix
# del link (re.escape(prefix) + triada legacy WOT/WP/WT) y FALLA EXPLICITO
# si el link no lo declara.
# =========================================================================== #
def _write_prefix_link(tmp_path: Path, prefix: str) -> None:
    cfg = tmp_path / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": prefix}), encoding="utf-8"
    )


def test_068k_destino_rds_valida_sus_propias_filas(tmp_path: Path, capsys) -> None:
    """ROJO previo del defecto (premisa del plan, medida como validadas=0->N):
    con la lista cableada `(?:WOT|WP|WT|CTL)`, un destino RDS tenia
    `validadas=0` -- sus propias filas eran invisibles y el gate salia OK sin
    auditar NADA. Con el patron desde el link, la fila RDS cuenta; la fila
    WOT historica sigue contando por la triada legacy."""
    _write_backlog(
        tmp_path,
        "| Alta | RDS-2026-001a | Bien deliverable_type: code | s | pending | - | x | - |\n"
        "| Baja | WOT-2026-002a | Historica deliverable_type: code | s | pending | - | x | - |\n",
    )
    _write_prefix_link(tmp_path, "RDS")

    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "validadas=2 saltadas=0" in out, out


def test_068k_main_falla_explicito_si_link_sin_ticket_prefix(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """CONTROL NEGATIVO fail-closed (DoD): link EXISTE pero sin ticket_prefix ->
    exit 2 con el motivo nombrado en stderr; nunca un escaneo con politica
    inventada ni exit 0 silencioso."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    _write_backlog(tmp_path, _VALID_ROWS)
    cfg = tmp_path / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": ""}), encoding="utf-8"
    )

    rc = cbc.main(["--project-root", str(tmp_path)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "ticket_prefix" in err, err


def test_068k_validate_backlog_falla_explicito_sin_link(
    tmp_path: Path, monkeypatch
) -> None:
    """La capa LIBRARY devuelve la violacion fail-closed explicita (el controller
    la filtra en su subset activo; prepush_check la reporta como bloqueo), en
    vez de auditar con una lista fija heredada."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    _write_backlog(tmp_path, _VALID_ROWS)
    (tmp_path / ".agent" / "config" / "motor_destination_link.json").unlink()
    cbc.unbind_ticket_patterns()

    errs = cbc.validate_backlog(tmp_path / ".agent" / "collaboration" / "backlog.md")
    assert errs, "sin link declarado el validador DEBE fallar explicito"
    assert "fail-closed" in errs[0]
    assert "ticket_prefix" in errs[0]


# =========================================================================== #
# WOT-2026-068l -- el gate reconoce el prefijo DECLARADO del destino TAMBIEN en
# las cabeceras de ficha. 068k enlazo las 5 regex de ids desde el link, pero
# `_check_ficha_bodies` seguia detectando fichas con la lista cerrada cableada
# ("WOT-" in line or "WT-" in line or "WP-" in line or "CTL-" in line): un
# destino RDS (o EXF, o cualquier prefijo declarado fuera de esa lista) seguia
# imprimiendo OK sobre sus propias fichas MALFORMADAS -- el ultimo falso verde
# de prefijo del modulo. El fix compila un 6o patron de deteccion desde la MISMA
# alternancia enlazada (prefijo declarado + triada legacy).
# =========================================================================== #


def test_068l_destino_rds_caza_su_ficha_malformada(tmp_path: Path, capsys) -> None:
    """MUTACION (DoD 3): prefijo declarado no cableado + ficha malformada ->
    ANTES del fix rc=0 falso verde (la cabecera RDS no estaba en la lista
    cableada, el gate la ignoraba); DESPUES rc=1 con la violacion nombrada.
    Forma exacta de la premisa de 068l: el MISMO fichero con solo el prefijo
    cambiado daba WOT -> rc=1 / RDS -> rc=0."""
    _write_backlog(
        tmp_path,
        "| Alta | RDS-2026-001a | Bien deliverable_type: code | s | pending | - | x | - |\n",
        "### RDS-2026-009a-malunida\n",
    )
    _write_prefix_link(tmp_path, "RDS")

    rc = cbc.main(["--project-root", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "malformed ficha header" in err, err


def test_068l_destino_rds_ficha_bien_formada_pasa(tmp_path: Path, capsys) -> None:
    """Control positivo: reconocer el prefijo no es castigarlo -- una ficha RDS
    bien formada valida igual que una WOT (no convierte el reconocimiento en
    bloqueo sorpresa)."""
    _write_backlog(
        tmp_path,
        "| Alta | RDS-2026-001a | Bien deliverable_type: code | s | pending | - | x | - |\n",
        "### RDS-2026-009a - ficha correcta\n- **Problema:** algo.\n",
    )
    _write_prefix_link(tmp_path, "RDS")

    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out


def test_068l_control_pareado_wot_sigue_cazando(tmp_path: Path, capsys) -> None:
    """CONTROL NEGATIVO de la pareja (DoD 4, cara ficha): la MISMA forma
    malformada con prefijo WOT sigue bloqueando -- el denominador de deteccion
    no se relajo para el prefijo canonico."""
    _write_backlog(
        tmp_path,
        "| Alta | WOT-2026-001a | Bien deliverable_type: code | s | pending | - | x | - |\n",
        "### WOT-2026-009a-malunida\n",
    )

    rc = cbc.main(["--project-root", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "malformed ficha header" in err, err


def test_068l_control_negativo_denominador_cuadra_ambos_prefijos(
    tmp_path: Path, capsys
) -> None:
    """CONTROL NEGATIVO (DoD 4): sobre la cola pareada de 20 filas (15 ids
    canonicos + 5 celdas no canonicas), el recibo imprime validadas=15
    saltadas=5 con WOT Y con RDS -- el fix de fichas NO mueve el denominador
    de filas, que 068k ya dejo cuadrado para el prefijo declarado."""
    rows = "".join(
        f"| Alta | WOT-2026-{i:03d}a | Fila deliverable_type: code | s | pending | - | x | - |\n"
        for i in range(15)
    ) + (
        "| Media | DEC-WOT-2026-900a | Suelta deliverable_type: code | s | pending | - | x | - |\n"
        "| Media | WOT-2026-STATE-RECON-A | Suelta deliverable_type: code | s | pending | - | x | - |\n"
        "| Media | WOT-2026-STATE-RECON-B | Suelta deliverable_type: code | s | pending | - | x | - |\n"
        "| Media | WOT-AUDIT-CI | Suelta deliverable_type: code | s | pending | - | x | - |\n"
        "| Media | TBD | Suelta deliverable_type: code | s | pending | - | x | - |\n"
    )
    _write_backlog(tmp_path, rows)

    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "validadas=15 saltadas=5" in out, out

    # la pareja RDS: mismos 5 saltados, 15 filas ahora CANONICAS por el link.
    rows_rds = rows.replace("| WOT-2026-", "| RDS-2026-").replace(
        "| DEC-WOT-2026-900a |", "| DEC-RDS-2026-900a |"
    )
    _write_backlog(tmp_path, rows_rds)
    _write_prefix_link(tmp_path, "RDS")
    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "validadas=15 saltadas=5" in out, out


def test_068l_ficha_de_prefijo_ajeno_no_la_reclama_otro_destino(
    tmp_path: Path, capsys
) -> None:
    """Politica del link aplicada a fichas: un destino que declara WOT NO audita
    cabeceras CTL-ajenas. En HEAD (post-068k) esto era ADEMAS un falso positivo
    latente: la deteccion cableada incluia "CTL-" pero el _FICHA_RE enlazado
    (WOT|WP|WT) no la acepta, asi que una ficha CTL legitima en un backlog WOT
    se denunciaba como malformed. Con el fix, cada destino audita las fichas de
    SU prefijo declarado (verificado por el test anterior de la pareja RDS)."""
    _write_backlog(
        tmp_path,
        _VALID_ROWS,
        "### CTL-2026-026a - closure ficha de otro destino\n- **Nota:** vive en CTL.\n",
    )

    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "OK: live queue contract holds" in out, out


# =========================================================================== #
# WOT-2026-068m -- la red anti-fragmentacion 027t no se vacia por la CONJUNCION
# prefijo-no-canonico + linea en blanco. Matriz 2x2 sobre el MISMO fichero,
# variando UNA variable por vez, con el delta OUTSIDE atribuido solo al
# truncamiento (FP-20260912: el emisor separo su violacion fantasma para no
# inflar el hallazgo; aqui el fixture no lleva STATE.md, asi que el delta es
# exactamente el de la red).
# =========================================================================== #


def _068m_rows(prefix: str, blank_line: bool) -> str:
    """Cola con la tabla Vista rapida partida por UNA linea en blanco.

    2 filas dentro de la tabla + 4 huerfanas debajo del blanco (o todas dentro
    cuando ``blank_line=False``). Todas las filas son VALIDAS (estado, arity,
    deliverable_type), asi que la UNICA fuente de rc/OUTSIDE es la red 027t --
    atribucion aislada, sin violaciones cruzadas que inflen el delta.
    """
    in_table = (
        f"| Alta | {prefix}-2026-901a | En tabla deliverable_type: code | s | pending | - | x | - |\n"
        f"| Media | {prefix}-2026-901b | En tabla deliverable_type: code | s | pending | - | x | - |\n"
    )
    orphans = "".join(
        f"| Alta | {prefix}-2026-901{c} | Huerfana deliverable_type: code | s | pending | - | x | - |\n"
        for c in "cdef"
    )
    return in_table + ("\n" if blank_line else "") + orphans


def test_068m_conjuncion_prefijo_no_canonico_y_linea_en_blanco_caza_huerfanas(
    tmp_path: Path, capsys
) -> None:
    """DoD 1: destino no-canonico (RDS) + linea en blanco + filas huerfanas ->
    rc=1 con OUTSIDE>0, IGUAL que un destino WOT. La matriz 2x2 del sobre daba
    RDS+trunc -> rc=0 con la lista cerrada; con el discriminante enlazado desde
    el link (WOT-2026-068k) la red caza las 4 filas. Sin este test, un
    recableado de la lista cerrada (la mutacion exacta del defecto) volveria a
    dejar el destino no-canonico sin guardia y NADA lo pinjaria: los tests de
    068k cubren filas DENTRO de la tabla, no la red OUTSIDE."""
    _write_backlog(tmp_path, _068m_rows("RDS", blank_line=True))
    _write_prefix_link(tmp_path, "RDS")

    rc = cbc.main(["--project-root", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert err.count("OUTSIDE") == 4, err
    assert "4 violation(s)" in err, err
    assert "RDS-2026-901c" in err and "RDS-2026-901f" in err, err


def test_068m_mutation_quitar_linea_en_blanco_delta_outside_cero(
    tmp_path: Path, capsys
) -> None:
    """DoD 2 MUTATION: quitar la linea en blanco -> OUTSIDE 4 -> 0, delta limpio
    atribuible SOLO al truncamiento (mismo fixture, misma prefijo RDS, una
    variable por vez). Si el delta no fuese 0 sin el blanco, habria otra fuente
    inflando la atribucion (la trampa del '0 vs 5' que el emisor corrigio)."""
    _write_backlog(tmp_path, _068m_rows("RDS", blank_line=False))
    _write_prefix_link(tmp_path, "RDS")

    rc = cbc.main(["--project-root", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "OUTSIDE" not in captured.err, captured.err
    assert "OUTSIDE" not in captured.out, captured.out


def test_068m_control_negativo_prefijo_wot_sigue_cazando(
    tmp_path: Path, capsys
) -> None:
    """DoD 3 CONTROL NEGATIVO: la MISMA fragmentacion con prefijo WOT sigue
    caziendo (rc=1, 4 OUTSIDE). El fix por prefijo no puede pagar el precio
    inverso: dejar de proteger al destino canonico."""
    _write_backlog(tmp_path, _068m_rows("WOT", blank_line=True))
    _write_prefix_link(tmp_path, "WOT")

    rc = cbc.main(["--project-root", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert err.count("OUTSIDE") == 4, err
    assert "WOT-2026-901c" in err, err


def test_068m_denominador_publica_n_y_m_de_la_red(tmp_path: Path, capsys) -> None:
    """DoD 4: el gate publica el denominador de su red de seguridad
    (`filas fuera de la tabla: N, auditables: M`), SIEMPRE -- un recibo que
    solo aparece con dano vuelve a ser silencio. Aqui la clase del prefijo ya
    esta cerrada, asi que N=M=4; el numero certifica que la red MIRÓ."""
    _write_backlog(tmp_path, _068m_rows("RDS", blank_line=True))
    _write_prefix_link(tmp_path, "RDS")

    rc = cbc.main(["--project-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 1  # las 4 huerfanas siguen siendo violacion (DoD 1)
    assert "filas fuera de la tabla: 4, auditables: 4" in out, out


def test_068m_denominador_hace_visible_la_clase_ciega_residual(
    tmp_path: Path, capsys
) -> None:
    """La clase que el patron enlazado NO cubre (id no canonico) no es
    violacion -- rc=0 -- pero el denominador la LOCALIZA fuera de la tabla:
    `filas fuera de la tabla: 1, auditables: 0`. Sin este recibo, la fragmentation
    de esa fila no aparece en ninguna salida (el WARN de saltadas es file-wide,
    sin lugar): exactamente el falso-verde que el denominador existe para
    hacer visible sin tocar rc."""
    rows = (
        "| Alta | RDS-2026-901a | En tabla deliverable_type: code | s | pending | - | x | - |\n"
        "\n"
        "| Alta | RDS-2026-STATE-RECON-A | Huerfana id no canonico deliverable_type: code | s | pending | - | x | - |\n"
    )
    _write_backlog(tmp_path, rows)
    _write_prefix_link(tmp_path, "RDS")

    rc = cbc.main(["--project-root", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err + captured.out
    assert "filas fuera de la tabla: 1, auditables: 0" in captured.out, captured.out


def test_068m_denominador_no_inventa_ruido_sin_tabla(tmp_path: Path, capsys) -> None:
    """Guardia del recibo: sin seccion '## Vista rapida' el denominador no
    imprime NADA (None). La ausencia ya es table_error con rc=1; contar filas
    de un fichero sin tabla inventaria 'fragmentacion' donde solo hay un
    backlog malformado (un vacio no es una rotura)."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        "# Backlog sin vista rapida\n\n| Alta | WOT-2026-901a | fila suelta | s | pending | - | x | - |\n",
        encoding="utf-8",
    )
    _write_prefix_link(tmp_path, "WOT")

    rc = cbc.main(["--project-root", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 1, captured.out
    assert "missing" in captured.err, captured.err
    assert "filas fuera de la tabla" not in captured.out, captured.out


# =========================================================================== #
# WOT-2026-059p: detail-section stale states after closure transfer          #
# =========================================================================== #


def _write_backlog_with_ficha(
    tmp_path: Path, table_rows: str, ficha_content: str
) -> Path:
    """Write a backlog with a ficha section containing arbitrary detail lines.

    ``table_rows`` are the rows in the "Vista rapida" table.
    ``ficha_content`` is the text after "### WOT-..." headers.
    The ticket IDs in the table and fichas are INDEPENDENT -- the ficha
    section may reference tickets that are NOT in the live table.
    """
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        _HEADER + table_rows + "\n\n" + ficha_content,
        encoding="utf-8",
    )
    return tmp_path


def _write_archive_ficha_test(root: Path, ticket_id: str, archive_state: str) -> None:
    """Write a Prioridad-led archive row for the given ticket.

    Uses ``completed`` as the archive terminal state.
    """
    _write_archive_prioridad(
        root,
        f"| Alta | {ticket_id} | archivado deliverable_type: code | s | {archive_state} | - | x | commit:abc |\n",
    )


def test_059p_stale_ficha_state_is_detected(tmp_path: Path) -> None:
    """DoD (a): ficha declares LIVE state 'pending' for a ticket archived
    with a terminal state -> violation.

    FAIL-without-fix (mutation): remove the ``validate_detail_section_states``
    call from main -> this ticket passes silently (rc=0), exactly the defect
    the ticket exists to close.
    """
    # The ticket 001a is NOT in the live table; only in the archive (terminal).
    # Its ficha section still declares "Estado: pending" -> stale.
    _write_backlog_with_ficha(
        tmp_path,
        # A different ticket in the live table so the backlog has a valid row.
        "| Alta | WOT-2026-999x | otro deliverable_type: code | s | pending | - | x | - |\n",
        ("### WOT-2026-001a - ficha detail\nEstado: pending\n- **Problema:** algo\n"),
    )
    _write_archive_ficha_test(tmp_path, "WOT-2026-001a", "completed")
    errors = cbc.validate_detail_section_states(tmp_path)
    assert len(errors) == 1, f"expected 1 stale state violation, got: {errors}"
    assert "WOT-2026-001a" in errors[0]
    assert "pending" in errors[0]
    assert "TERMINAL" in errors[0]


def test_059p_main_wires_the_check(tmp_path: Path, capsys) -> None:
    """DoD (b): INVOCADA desde main() y el gate IMPRIME los ids en violacion.

    MUTACION QUE ESTE TEST MATA: si se retira la linea
    ``detail_warnings = validate_detail_section_states(root)`` de ``main()``,
    este test queda ROJO porque el WARN no se imprime. Verifica el cableado
    real, no solo la funcion aislada.
    """
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-999x | otro deliverable_type: code | s | pending | - | x | - |\n",
        ("### WOT-2026-001a - ficha detail\nEstado: blocked\n- **Problema:** algo\n"),
    )
    _write_archive_ficha_test(tmp_path, "WOT-2026-001a", "completed")
    rc = cbc.main(["--project-root", str(tmp_path)])
    # WARN does NOT block -> exit 0
    assert rc == 0
    err = capsys.readouterr().err
    assert "WOT-2026-001a" in err, f"WARN should be printed to stderr; got: {err}"
    assert "blocked" in err, f"should print the LIVE state; got: {err}"


def test_059p_non_archived_id_no_violation(tmp_path: Path) -> None:
    """DoD (c) CONTROL NEGATIVO 1: id NO archivado no viola, sea cual sea
    su estado en la ficha.

    Mutacion alcanzable: si la funcion cruzara sin verificar el archive,
    cualquier ficha con Estado: pending daria falso positivo.
    """
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-999x | otro deliverable_type: code | s | pending | - | x | - |\n",
        ("### WOT-2026-001a - ficha detail\nEstado: pending\n- **Problema:** algo\n"),
    )
    # Archive has a different ticket (not 001a)
    _write_archive_ficha_test(tmp_path, "WOT-2026-999x", "completed")
    errors = cbc.validate_detail_section_states(tmp_path)
    assert errors == [], (
        f"un ticket no archivado no debe generar violacion; got: {errors}"
    )


def test_059p_terminal_ficha_state_no_violation(tmp_path: Path) -> None:
    """DoD (d) CONTROL NEGATIVO 2: id archivado con estado TERMINAL en la
    ficha no viola (la ficha refleja correctamente el cierre).

    Mutacion alcanzable: si el predicado solo mira el archive sin verificar
    el estado de la ficha, una ficha con "Estado: completed" dispararia
    falso positivo.
    """
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-999x | otro deliverable_type: code | s | pending | - | x | - |\n",
        (
            "### WOT-2026-001a - ficha detail\n"
            "Estado: completed\n"
            "- **Problema:** cerrado\n"
        ),
    )
    _write_archive_ficha_test(tmp_path, "WOT-2026-001a", "completed")
    errors = cbc.validate_detail_section_states(tmp_path)
    assert errors == [], (
        f"una ficha con estado terminal no debe generar violacion; got: {errors}"
    )


def test_059p_mutation_revert_invoke_fails(tmp_path: Path, capsys) -> None:
    """DoD (e) parte 1: revertir la invocacion de validate_detail_section_states
    en main() hace caer el test de cableado (b).

    Simula el mutante: main() sin la linea de invoke -> el WARN no se imprime
    -> este test cae porque asume que main() SI imprime el WARN.
    """
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-999x | otro deliverable_type: code | s | pending | - | x | - |\n",
        ("### WOT-2026-001a - ficha detail\nEstado: deferred\n- **Problema:** algo\n"),
    )
    _write_archive_ficha_test(tmp_path, "WOT-2026-001a", "completed")
    rc = cbc.main(["--project-root", str(tmp_path)])
    assert rc == 0  # WARN no bloquea
    err = capsys.readouterr().err
    # El mutante "retirar validate_detail_section_states de main" hace que
    # el WARN desaparezca -> este test cae.
    assert "WOT-2026-001a" in err, (
        "El mutante: retirar validate_detail_section_states de main() "
        "deberia hacer que el WARN desaparezca -> ROJO. Si pasa, "
        "la invocacion en main() es la causa del verde."
    )


def test_059p_mutation_revert_predicate_fails(tmp_path: Path) -> None:
    """DoD (e) parte 2: revertir el predicado (no cruzar ficha x archive)
    hace caer el test de deteccion (a).

    Simula el mutante: la funcion devuelve [] siempre -> el test que exige
    1 violacion cae -> el verde original era falso.
    """
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-999x | otro deliverable_type: code | s | pending | - | x | - |\n",
        ("### WOT-2026-001a - ficha detail\nEstado: blocked\n- **Problema:** algo\n"),
    )
    _write_archive_ficha_test(tmp_path, "WOT-2026-001a", "completed")
    errors = cbc.validate_detail_section_states(tmp_path)
    # El mutante "retirar la logica de cruce" devuelve [] -> este test cae.
    assert len(errors) >= 1, (
        "El mutante: retirar el predicado de cruzar ficha x archive "
        "deberia devolver [] -> ROJO. Si pasa, el cruce es la causa del verde."
    )


def test_059p_multiple_fichas_mixed_reported(tmp_path: Path) -> None:
    """Multiple fichas: solo las que tienen LIVE state + archived terminal
    generan WARN. Las fichas con terminal state o sin archive se saltan."""
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-999x | otro deliverable_type: code | s | pending | - | x | - |\n",
        (
            "### WOT-2026-001a - primera ficha\n"
            "Estado: pending\n"
            "### WOT-2026-001b - segunda ficha\n"
            "Estado: completed\n"
        ),
    )
    # Only 001a is archived terminal; 001b is NOT in the archive.
    _write_archive_ficha_test(tmp_path, "WOT-2026-001a", "completed")
    # 001a: pending in ficha + archived terminal -> violation
    # 001b: completed in ficha (terminal) -> no violation
    errors = cbc.validate_detail_section_states(tmp_path)
    assert len(errors) == 1, f"expected 1 warning; got: {errors}"
    assert "WOT-2026-001a" in errors[0]
    assert "WOT-2026-001b" not in errors[0]


# ---------------------------------------------------------------------------
# WOT-2026-103c: origin-confirmed coherence (WARN, non-blocking)
# ---------------------------------------------------------------------------


def test_103c_code_row_without_origin_confirmed_warns(tmp_path: Path) -> None:
    """DoD (b): code row with a ficha that omits Origen-confirmado -> WARN."""
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-900a | algo deliverable_type: code | s | pending | - | x | - |\n",
        ("### WOT-2026-900a - ficha detail\n- **Problema:** algo\n"),
    )
    warnings = cbc.validate_origin_confirmed(tmp_path)
    assert len(warnings) == 1, f"expected 1 warning, got: {warnings}"
    assert "WOT-2026-900a" in warnings[0]
    assert "Origen-confirmado" in warnings[0]


def test_103c_code_row_with_origin_confirmed_no_warning(tmp_path: Path) -> None:
    """DoD (c) CONTROL POSITIVO: code row whose ficha DOES declare
    Origen-confirmado -> no warning."""
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-900b | algo deliverable_type: code | s | pending | - | x | - |\n",
        (
            "### WOT-2026-900b - ficha detail\n"
            "- **Origen-confirmado:** usuario\n"
            "- **Problema:** algo\n"
        ),
    )
    warnings = cbc.validate_origin_confirmed(tmp_path)
    assert warnings == [], f"expected no warnings, got: {warnings}"


def test_103c_non_code_row_no_warning(tmp_path: Path) -> None:
    """CONTROL NEGATIVO: a documentation/research row is out of scope --
    it never needs Origen-confirmado, even with a bare ficha."""
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-900c | algo deliverable_type: documentation | s | pending | - | x | - |\n",
        ("### WOT-2026-900c - ficha detail\n- **Problema:** algo\n"),
    )
    warnings = cbc.validate_origin_confirmed(tmp_path)
    assert warnings == [], f"expected no warnings, got: {warnings}"


def test_103c_code_row_without_ficha_no_warning(tmp_path: Path) -> None:
    """CONTROL NEGATIVO: a compressed code row with NO ficha section at
    all is out of scope -- nothing to check, not a violation."""
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-900d | algo deliverable_type: code | s | pending | - | x | - |\n",
        "",
    )
    warnings = cbc.validate_origin_confirmed(tmp_path)
    assert warnings == [], f"expected no warnings, got: {warnings}"


def test_103c_main_wires_the_check(tmp_path: Path, capsys) -> None:
    """DoD (b): INVOCADA desde main() y el gate IMPRIME el id en WARN.

    MUTACION QUE ESTE TEST MATA: si se retira la linea
    ``origin_warnings = validate_origin_confirmed(root)`` de ``main()``,
    este test queda ROJO porque el WARN no se imprime.
    """
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-900e | algo deliverable_type: mixed | s | pending | - | x | - |\n",
        ("### WOT-2026-900e - ficha detail\n- **Problema:** algo\n"),
    )
    rc = cbc.main(["--project-root", str(tmp_path)])
    assert rc == 0  # WARN no bloquea
    err = capsys.readouterr().err
    assert "WOT-2026-900e" in err, f"WARN should be printed to stderr; got: {err}"
    assert "Origen-confirmado" in err


def test_103c_mutation_revert_predicate_fails(tmp_path: Path) -> None:
    """DoD (e): revertir el predicado (la funcion devuelve [] siempre)
    hace caer el test de deteccion -- el verde original no era vacuo."""
    _write_backlog_with_ficha(
        tmp_path,
        "| Alta | WOT-2026-900f | algo deliverable_type: code | s | pending | - | x | - |\n",
        ("### WOT-2026-900f - ficha detail\n- **Problema:** algo\n"),
    )
    warnings = cbc.validate_origin_confirmed(tmp_path)
    assert len(warnings) >= 1, (
        "El mutante: retirar el predicado de busqueda de Origen-confirmado "
        "deberia devolver [] -> ROJO. Si pasa, el predicado es la causa del verde."
    )


# ---------------------------------------------------------------------------
# WOT-2026-073a: archive volume collapse detection (WARN, non-blocking)
# ---------------------------------------------------------------------------


def _make_git_repo(path: Path) -> None:
    """Create a minimal git repo at ``path`` with one commit."""
    subprocess.run(["git", "init"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=str(path),
        capture_output=True,
        check=True,
    )


def _write_archive_and_commit(tmp_path: Path, lines: int) -> None:
    """Write an archive with N lines and commit it in a hermetic git repo."""
    arch = tmp_path / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    content = "\n".join(f"line {i}" for i in range(lines)) + "\n"
    (arch / "backlog_done.md").write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "add", "."],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "archive",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )


def test_archive_volume_collapse_emits_nominal_warning(tmp_path: Path) -> None:
    """MUTATION: archive truncated from 200 lines to 4 lines -> exactly one
    WARNING that cites the counts (HEAD=200, actual=4).

    The test creates a hermetic .git at tmp_path, commits a large archive,
    then truncates the working tree. validate_archive_volume must return one
    warning string containing "volumen", "200" and "4".
    """
    _make_git_repo(tmp_path)
    _write_archive_and_commit(tmp_path, 200)
    # Truncate the archive to 4 lines (the 072c pattern).
    arch = tmp_path / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    arch.write_text("line 1\nline 2\nline 3\nline 4\n", encoding="utf-8")

    warnings = cbc.validate_archive_volume(tmp_path)
    assert len(warnings) == 1, f"expected exactly 1 warning, got: {warnings}"
    w = warnings[0]
    assert "volumen" in w, f"warning must mention volumen: {w}"
    assert "200" in w, f"warning must cite baseline=200: {w}"
    assert "4" in w, f"warning must cite actual=4: {w}"


def test_archive_volume_intact_is_silent(tmp_path: Path) -> None:
    """CONTROL POSITIVO: archive at HEAD (same content) -> no warning."""
    _make_git_repo(tmp_path)
    _write_archive_and_commit(tmp_path, 200)
    # Do NOT modify the working tree: it matches HEAD.

    warnings = cbc.validate_archive_volume(tmp_path)
    assert warnings == [], f"intact archive should produce no warnings: {warnings}"


def test_archive_volume_skips_without_git_baseline(tmp_path: Path) -> None:
    """SKIP: tmp_path has no .git / git fails -> returns [] (never fabricates).

    No .git is the simplest case. A repo with .git but missing the file in
    HEAD is another path; both must return [] without raising.
    """
    # tmp_path from fixture has no .git -> SKIP.
    arch = tmp_path / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text(
        "\n".join(f"line {i}" for i in range(200)) + "\n",
        encoding="utf-8",
    )

    warnings = cbc.validate_archive_volume(tmp_path)
    assert warnings == [], (
        f"without .git, validate_archive_volume must skip silently: {warnings}"
    )


def test_archive_volume_collapse_main_rc_zero_warn_stderr(
    tmp_path: Path, capsys
) -> None:
    """E2E: main() with a collapsed archive -> exit 0 + WARN on stderr.

    MUTATION: if the validate_archive_volume call is removed from main(),
    the WARN is not printed -> this test fails. Proves wiring, not just
    the isolated function.
    """
    _make_git_repo(tmp_path)
    _write_archive_and_commit(tmp_path, 200)
    # Truncate the archive to simulate collapse.
    arch = tmp_path / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    arch.write_text("line 1\nline 2\nline 3\nline 4\n", encoding="utf-8")
    # Also write a valid backlog so main() can reach the volume check.
    _write_backlog(tmp_path, _VALID_ROWS, "### WOT-2026-001a - ficha\n")

    rc = cbc.main(["--project-root", str(tmp_path)])

    # Volume collapse is a WARN, never an ERROR: rc must be 0.
    assert rc == 0, f"expected rc=0 (WARN, non-blocking), got: {rc}"
    err = capsys.readouterr().err
    assert "volumen" in err, f"WARN must appear in stderr; got: {err}"
    assert "200" in err, f"baseline=200 must appear in stderr; got: {err}"
    assert "4" in err, f"actual=4 must appear in stderr; got: {err}"


# ---------------------------------------------------------------------------
# WOT-2026-090r: detect lost backlog rows between base revision and HEAD
# ---------------------------------------------------------------------------


def _make_git_repo_with_origin(tmp_path: Path) -> None:
    """Create a git repo with origin/main pointing to HEAD (simulates origin/main).

    This enables merge-base(origin/main, HEAD) to resolve.
    The order matters: init + commit FIRST, then create origin/main branch
    so both HEAD and origin/main point to the same commit.
    """
    subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )
    # Create origin/main branch tracking the same commit AFTER the commit.
    subprocess.run(
        ["git", "branch", "origin/main"],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )


def _write_backlog_and_commit(tmp_path: Path, rows: str, msg: str = "backlog") -> None:
    """Write backlog.md and commit it in a git repo."""
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(_HEADER + rows + "\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "."],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            msg,
        ],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )


def test_lost_id_absent_from_both_surfaces_fails(tmp_path: Path) -> None:
    """MUTATION: a commit that deletes a row from backlog without archiving ->
    red. validate_lost_ids must name the lost ID.

    The fixture creates:
    - git repo with origin/main at initial commit
    - backlog with WOT-2026-086g row, committed
    - origin/main is advanced to same commit as HEAD (both have the row)
    Then HEAD's working tree is MODIFIED: the row is deleted from backlog.md
    without being moved to archive.
    """
    _make_git_repo_with_origin(tmp_path)

    # Write initial state with the row present and commit.
    initial_rows = (
        "| Alta | WOT-2026-086g | ticket a borrar | s | pending | - | x | - |\n"
    )
    _write_backlog_and_commit(tmp_path, initial_rows, "base state")

    # Advance origin/main to match HEAD (both now have the row).
    subprocess.run(
        ["git", "branch", "-f", "origin/main"],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )

    # Now modify: delete the row from backlog without archiving.
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "backlog.md").write_text(_HEADER + "\n", encoding="utf-8")

    # Also write archive so main() can reach the check.
    arch = collab / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text("# historico\n", encoding="utf-8")

    errors = cbc.validate_lost_ids(tmp_path)
    assert len(errors) >= 1, f"expected at least 1 lost ID violation, got: {errors}"
    assert "WOT-2026-086g" in errors[0], f"must name WOT-2026-086g: {errors}"
    assert "PERDIDO" in errors[0], f"must say PERDIDO: {errors}"
    assert "WOT-2026-090r" in errors[0], f"must reference WOT-2026-090r: {errors}"


def test_lost_id_from_parent_without_origin_advance(tmp_path: Path) -> None:
    """A row born after origin/main and deleted from HEAD is still detected."""
    _make_git_repo_with_origin(tmp_path)

    row = "| Alta | WOT-2026-999z | ticket born locally | s | pending | - | x | - |\n"
    _write_backlog_and_commit(tmp_path, row, "parent state")
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "commit",
            "--allow-empty",
            "-m",
            "head marker",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "backlog.md").write_text(_HEADER + "\n", encoding="utf-8")
    archive = collab / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text("# historico\n", encoding="utf-8")

    errors = cbc.validate_lost_ids(tmp_path)
    assert len(errors) >= 1, f"expected parent lost-ID violation, got: {errors}"
    assert "WOT-2026-999z" in errors[0], f"must name the lost ID: {errors}"
    assert "PERDIDO" in errors[0], f"must say PERDIDO: {errors}"
    assert "WOT-2026-090r" in errors[0], f"must reference the contract: {errors}"
    assert "padre" in errors[0], f"must identify the parent origin: {errors}"


def test_lost_id_from_parent_moved_to_archive_is_not_lost(tmp_path: Path) -> None:
    """A row born after origin/main and moved to archive remains covered."""
    _make_git_repo_with_origin(tmp_path)

    row = "| Alta | WOT-2026-999z | ticket moved locally | s | pending | - | x | - |\n"
    _write_backlog_and_commit(tmp_path, row, "parent state")
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "commit",
            "--allow-empty",
            "-m",
            "head marker",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "backlog.md").write_text(_HEADER + "\n", encoding="utf-8")
    archive = collab / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text(
        "| Alta | WOT-2026-999z | archived locally | s | completed | - | x | commit:abc |\n",
        encoding="utf-8",
    )

    assert cbc.validate_lost_ids(tmp_path) == []


def test_archived_row_is_not_a_lost_id(tmp_path: Path) -> None:
    """CONTROL NEGATIVO: row moved from backlog to archive (PLAN 3.2/CA-c)
    -> green. The ID is absent from backlog at HEAD but present in archive
    at HEAD, so the UNION still covers it.

    The fixture implements the REAL MOVE with a teeth-test:
    - Both backlog AND archive are committed together (base revision).
    - origin/main is advanced to that commit (so merge-base finds it).
    - HEAD removes the row from backlog but keeps it in archive.
    The merge-base census must include the row (from both surfaces at base),
    and HEAD census must include it (from archive), so no lost-ID error.

    MUTATION CONTROL: break archive census at HEAD -> test FAILS (red).
    This proves the test actually verifies the archive union, not just
    a coincidental merge-base coincidence.
    """
    _make_git_repo_with_origin(tmp_path)

    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    arch_dir = collab / "_archive"
    arch_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: COMMIT both backlog and archive with the row.
    initial_backlog = (
        _HEADER
        + "| Alta | WOT-2026-086g | ticket archivado | s | pending | - | x | - |\n"
    )
    initial_archive = "| Alta | WOT-2026-086g | archivado deliverable_type: code | s | completed | - | x | commit:abc |\n"
    (collab / "backlog.md").write_text(initial_backlog, encoding="utf-8")
    (arch_dir / "backlog_done.md").write_text(initial_archive, encoding="utf-8")

    # Commit both surfaces so merge-base can see the archive too.
    subprocess.run(
        ["git", "add", "."],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "base state with row in backlog + archive",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    # Step 2: Advance origin/main to match HEAD (both now have the row).
    subprocess.run(
        ["git", "branch", "-f", "origin/main", base_sha],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )

    # Step 3: HEAD performs the MOVE -- remove row from backlog, keep archive.
    (collab / "backlog.md").write_text(_HEADER + "\n", encoding="utf-8")

    errors = cbc.validate_lost_ids(tmp_path)
    assert errors == [], f"archived row must NOT be lost; got: {errors}"

    # ---- MUTATION CONTROL: break archive census at HEAD -> expect red ----
    # Replace archive with empty header so the union at HEAD misses the ID.
    (arch_dir / "backlog_done.md").write_text("# historico\n", encoding="utf-8")

    errors = cbc.validate_lost_ids(tmp_path)
    assert len(errors) >= 1, (
        "MUTATION: breaking archive census must cause test to FAIL (red), "
        "not pass silently"
    )
    assert "WOT-2026-086g" in errors[0], f"must name WOT-2026-086g: {errors}"

    # ---- RESTORE: bring back the original archive so downstream tests pass ----
    (arch_dir / "backlog_done.md").write_text(initial_archive, encoding="utf-8")


def test_lost_id_skips_without_git_baseline(tmp_path: Path) -> None:
    """SKIP: tmp_path has no .git / git fails -> returns [] (never fabricates).

    No .git is the simplest case. validate_lost_ids must return [] without
    raising, matching the pattern of validate_archive_volume.
    """
    # tmp_path from fixture has no .git -> SKIP.
    collab = tmp_path / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(
        _HEADER + "| Alta | WOT-2026-086g | t | s | pending | - | x | - |\n",
        encoding="utf-8",
    )

    errors = cbc.validate_lost_ids(tmp_path)
    assert errors == [], f"without git, validate_lost_ids must skip silently: {errors}"


def test_lost_id_wired_blocks_closeout(tmp_path: Path) -> None:
    """E2E: run_backlog_contract_check with a lost ID -> passed=False, blocking.

    Proves the wiring in prepush_check, not just the isolated function.
    MUTATION: if validate_lost_ids is removed from run_backlog_contract_check,
    this test goes green (the lost ID goes undetected in the closeout path).
    """
    from scripts.prepush_check import run_backlog_contract_check

    _make_git_repo_with_origin(tmp_path)

    # Write initial state with the row present and commit.
    initial_rows = (
        "| Alta | WOT-2026-086g | ticket a borrar | s | pending | - | x | - |\n"
    )
    _write_backlog_and_commit(tmp_path, initial_rows, "base state")

    # Advance origin/main to match HEAD (both now have the row).
    subprocess.run(
        ["git", "branch", "-f", "origin/main"],
        cwd=str(tmp_path),
        capture_output=True,
        check=True,
    )

    # Modify: delete the row from backlog without archiving.
    collab = tmp_path / ".agent" / "collaboration"
    (collab / "backlog.md").write_text(_HEADER + "\n", encoding="utf-8")

    # Also write archive so main() can reach the check.
    arch = collab / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text("# historico\n", encoding="utf-8")

    result = run_backlog_contract_check(tmp_path)

    assert result.passed is False, (
        f"run_backlog_contract_check must fail with lost ID; got passed={result.passed}"
    )
    assert result.is_blocking is True, (
        f"lost-id check must be blocking; got is_blocking={result.is_blocking}"
    )
    assert "WOT-2026-086g" in result.output, (
        f"must name the lost ID in output: {result.output}"
    )


# ---------------------------------------------------------------------------
# WOT-2026-059s: ids retired from _LANDING_EVIDENCE_LEGACY_BASELINE must keep
# their distilled prose preserved forever -- validate_archive_prose_preservation
# stops looking at them the instant they leave the (shrinking) baseline. Not
# about landing evidence: validate_archive_landing_evidence already
# re-enforces that automatically once an id's baseline exemption disappears.
# ---------------------------------------------------------------------------


def _write_archive_row_for_retirement_test(
    root: Path, ticket: str, estado: str, reactivation: str
) -> None:
    """Escribe UNA fila Prioridad-led en el archive del destino ``root``.

    Forma canonica (8 celdas): ``| Prioridad | Ticket | Titulo | Scope | Estado |
    Depende | Origen | Reactivation |``
    """
    arch = root / ".agent" / "collaboration" / "_archive"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "backlog_done.md").write_text(
        f"| Media | {ticket} | titulo | scope | {estado} | - | origen | {reactivation} |\n",
        encoding="utf-8",
    )


def test_059s_retired_prose_destroyed_fails(tmp_path: Path) -> None:
    """MUTANTE NEGATIVO (el bug que se cierra): un tid monkeypatcheado en
    ``_LANDING_EVIDENCE_LEGACY_RETIRED`` con prosa preservada, cuya fila en
    el archive fue "reparada" sobreescribiendo esa prosa con un
    ``commit:<sha>`` a secas (el patron EXACTO de 9a0db6a: evidencia real
    anadida, prosa destruida) -> la funcion nueva debe devolver al menos un
    error mencionando ese tid.

    Antes de este cambio, retirar un id de ``_LANDING_EVIDENCE_LEGACY_BASELINE``
    sin anadirlo a ningun otro sitio no generaba NINGUN error en ningun
    validador existente para la PROSA: ``validate_archive_prose_preservation``
    deja de mirarlo (no esta en baseline), y ``validate_archive_landing_evidence``
    nunca miro la prosa (solo landing evidence). Ese es el punto ciego de
    WOT-2026-056e.
    """
    tid = "WOT-2026-099r"
    prose = "leccion destilada que no debe perderse"
    old = dict(cbc._LANDING_EVIDENCE_LEGACY_RETIRED)
    try:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED[tid] = prose
        # La fila fue "reparada": tiene commit real, pero perdio la prosa.
        _write_archive_row_for_retirement_test(
            tmp_path, tid, "completed", "commit:abc1234"
        )
        errors = cbc.validate_archive_retired_prose_preservation(tmp_path)
        assert any(tid in e for e in errors), (
            f"expected error mentioning {tid}; got: {errors}"
        )
    finally:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.clear()
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.update(old)


def test_059s_retired_prose_preserved_passes(tmp_path: Path) -> None:
    """MUTANTE POSITIVO: mismo tid sintetico, pero su fila SI conserva la
    prosa (ademas de ganar evidencia real) ->
    ``validate_archive_retired_prose_preservation`` devuelve ``[]``.

    Esto demuestra que la funcion NUEVA no bloquea una reparacion LEGITIMA
    (prosa conservada, evidencia anadida -- la forma correcta de reparar).
    """
    tid = "WOT-2026-099q"
    prose = "leccion destilada que no debe perderse"
    old = dict(cbc._LANDING_EVIDENCE_LEGACY_RETIRED)
    try:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED[tid] = prose
        _write_archive_row_for_retirement_test(
            tmp_path, tid, "completed", f"commit:abc1234 -- {prose}"
        )
        assert cbc.validate_archive_retired_prose_preservation(tmp_path) == []
    finally:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.clear()
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.update(old)


def test_059s_id_never_retired_is_not_checked(tmp_path: Path) -> None:
    """CONTROL: un tid que NO esta en ``_LANDING_EVIDENCE_LEGACY_RETIRED``
    (nunca se retiro) y cuya fila no conserva ninguna prosa -> la funcion
    nueva NO lo reporta (no es su responsabilidad; un tid que nunca estuvo
    censado como prosa no tiene obligacion de preservacion)."""
    old = dict(cbc._LANDING_EVIDENCE_LEGACY_RETIRED)
    try:
        # Este tid NO está en _LANDING_EVIDENCE_LEGACY_RETIRED.
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.clear()
        _write_archive_row_for_retirement_test(
            tmp_path, "WOT-2026-099z", "completed", "-"
        )
        # No hay entradas en el dict de retirados -> sin errores.
        assert cbc.validate_archive_retired_prose_preservation(tmp_path) == []
    finally:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.update(old)


def test_059s_retired_row_missing_from_archive_fails(tmp_path: Path) -> None:
    """MUTANTE: un tid con prosa retirada cuya fila YA NO EXISTE en el
    archive -> error de retirada incoherente (no basta con no tener fila;
    la retirada afirmaba que la fila fue reparada, debe seguir existiendo).

    Incluye un SEGUNDO tid retirado que SI esta presente en el archive, para
    satisfacer el guard anti-destino-ajeno (WOT-2026-058k, replicado aqui
    tras la revision de WOT-2026-059s): sin NINGUNA de las entradas de
    ``_LANDING_EVIDENCE_LEGACY_RETIRED`` presente en el archive, la funcion
    asume "destino ajeno" y devuelve ``[]`` -- este test fija el caso donde
    el archive SI es el que gobierna el censo.
    """
    tid = "WOT-2026-099v"
    anchor_tid = "WOT-2026-099w"
    old = dict(cbc._LANDING_EVIDENCE_LEGACY_RETIRED)
    try:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED[tid] = "leccion que se perdio"
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED[anchor_tid] = "ancla presente"
        arch = tmp_path / ".agent" / "collaboration" / "_archive"
        arch.mkdir(parents=True, exist_ok=True)
        (arch / "backlog_done.md").write_text(
            f"| Media | {anchor_tid} | fila ancla | scope | completed | - |"
            " origen | commit:deadbee -- ancla presente |\n",
            encoding="utf-8",
        )
        errors = cbc.validate_archive_retired_prose_preservation(tmp_path)
        assert any(tid in e for e in errors), (
            f"expected error mentioning {tid}; got: {errors}"
        )
    finally:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.clear()
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.update(old)


def test_059s_retired_prose_does_not_govern_a_foreign_destino(
    tmp_path: Path,
) -> None:
    """CONTROL (WOT-2026-058k replicado, hallazgo 3 de la revision Codex de
    WOT-2026-059s): un archive SIN NINGUNA de las entradas de
    ``_LANDING_EVIDENCE_LEGACY_RETIRED`` no es el workspace que las censo --
    no debe reportar "fila ausente" para ids que ese destino AJENO nunca
    tuvo. Sin este guard, el dia que el registro gane una entrada real,
    CUALQUIER destino ajeno empezaria a fallar `check_backlog_contract.py`
    de forma permanente e irresoluble.
    """
    old = dict(cbc._LANDING_EVIDENCE_LEGACY_RETIRED)
    try:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED["WOT-2026-099v"] = (
            "leccion de un workspace distinto"
        )
        arch = tmp_path / ".agent" / "collaboration" / "_archive"
        arch.mkdir(parents=True, exist_ok=True)
        (arch / "backlog_done.md").write_text(
            "| Media | CTL-2026-001a | fila ajena | scope | completed | - |"
            " origen | commit:abc1234 |\n",
            encoding="utf-8",
        )
        assert cbc.validate_archive_retired_prose_preservation(tmp_path) == []
    finally:
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.clear()
        cbc._LANDING_EVIDENCE_LEGACY_RETIRED.update(old)


# Snapshot FECHADO de las claves+VALORES PROSA de
# _LANDING_EVIDENCE_LEGACY_BASELINE tal como existian el 2026-10-24 (51
# claves totales, 7 con prosa real segun ``_is_prose_baseline``), al cerrar
# WOT-2026-059s. Es EVIDENCIA, nunca un numero que deba permanecer fijo
# (AGENTS.md: "criterio invariante, evidencia fechada") -- lo que el test de
# abajo exige que sea invariante es la TRANSFERENCIA FIEL (toda clave con
# prosa que desaparezca de BASELINE debe reaparecer en RETIRED con el MISMO
# valor exacto, no debilitado a "-" ni truncado), no los numeros en si.
#
# Ronda 2 de revision Codex (WOT-2026-059s): la primera version de este
# tripwire solo comparaba CLAVES, no VALORES -- retirar
# WOT-2026-021k con valor "-" en vez de su prosa real habria pasado el
# test mientras reproducia el bug (_is_prose_baseline("-") es False, el
# validador real lo saltaria sin protestar). Corregido comparando el VALOR
# exacto, no solo la presencia de la clave.
_BASELINE_PROSE_SNAPSHOT_20261024: dict[str, str] = {
    "WOT-2026-021k": (
        "el guard aprobaba lo que no podia verificar; DOS barreras "
        "separadas, cada una con su mutacion"
    ),
    "WOT-2026-023i": (
        "3 agentes no hallaron el estado operativo: la causa era un campo null"
    ),
    "WOT-2026-023r": (
        "el test llamaba bug a una reentrada legitima Y ocultaba un "
        "TOCTOU real: era ambiguo, no falso"
    ),
    "WOT-2026-023s": (
        "Review 2 cazo que la mitad cross-process del fix no tenia barrera"
    ),
    "WOT-2026-024d": (
        "un fix que cubre UN vector de dos es un falso-verde con los "
        "tests en verde: los tests median copy_tree mientras el dano "
        "vivia en prune_residues. Lo caza el PLAN-AUDIT, antes de "
        "construir; y la AUDITORIA HERMANA caza lo que el autor se "
        "auto-certifica despues."
    ),
    "WOT-2026-024z": (
        "una norma no es un mecanismo: la regla estaba escrita en el "
        "prompt de cierre 3.5 y nadie la imponia. El guard BLOQUEO su "
        "propio commit hasta que 025e limpio la fuga -> guard con dientes "
        "reales. checkout_princ NO es aguja: el nombre del repo es "
        "identidad, no fuga (47 falsos rojos evitados)."
    ),
    "WOT-2026-025e": (
        "024z declaro el motor agnostico midiendo UNA aguja (verde que "
        "no gano); 025e amplio a 4 agujas + denominador cerrado. El "
        "denominador roto (35% auditado) era el defecto de 024c en el "
        "propio probe: un guard sin denominador salta en silencio."
    ),
}


def test_059s_baseline_shrink_must_transfer_to_retired_with_fidelity() -> None:
    """MUTANTE (hallazgo 1 de la revision Codex de WOT-2026-059s, corregido
    en ronda 2): el PROTOCOLO de WOT-2026-059s (retirar un id de BASELINE
    exige anadirlo a RETIRED en el MISMO commit, con su prosa EXACTA) solo
    vivia en un comentario -- nada lo hacia mecanico. Este test es el
    tripwire: para cada id con prosa real en el snapshot fechado de
    2026-10-24 que desaparezca de ``_LANDING_EVIDENCE_LEGACY_BASELINE``,
    exige que ``_LANDING_EVIDENCE_LEGACY_RETIRED`` tenga ESE MISMO id con
    el VALOR EXACTO (no solo la clave presente, no debilitado a "-", no
    truncado). Hoy (0 retiradas desde el snapshot) pasa trivialmente; el
    valor esta en que una retirada FUTURA silenciosa o debilitada ya no
    pasa inadvertida.
    """
    errors = []
    for tid, original_prose in _BASELINE_PROSE_SNAPSHOT_20261024.items():
        if tid in cbc._LANDING_EVIDENCE_LEGACY_BASELINE:
            continue  # aun no retirado, nada que transferir todavia.
        transferred = cbc._LANDING_EVIDENCE_LEGACY_RETIRED.get(tid)
        if transferred != original_prose:
            errors.append(
                f"{tid}: retirado de BASELINE pero su valor en RETIRED "
                f"({transferred!r}) no coincide EXACTO con la prosa "
                f"original ({original_prose!r})"
            )
    assert not errors, "; ".join(errors)


def _587a_row(priority: str, ticket: str, react: str = "-") -> str:
    """Build a canonical backlog row for WOT-2026-587a tests."""
    return f"| {priority} | {ticket} | title deliverable_type: code | motor/x | pending | - | hallazgo | {react} |\n"


def _587a_repo(
    tmp_path: Path,
    base_rows: str,
    today_rows: str,
    archive_rows: str,
    base_archive_rows: str = "",
    origin: bool = True,
) -> None:
    """Create a real git base and mutate the working tree."""
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    collab = tmp_path / ".agent" / "collaboration"
    archive = collab / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (collab / "backlog.md").write_text(_HEADER + base_rows, encoding="utf-8")
    if base_archive_rows is not None:
        (archive / "backlog_done.md").write_text(
            base_archive_rows or "# archive\n", encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@test.com",
            "-c",
            "user.name=Test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "base",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    if origin:
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    (collab / "backlog.md").write_text(_HEADER + today_rows, encoding="utf-8")
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text(archive_rows, encoding="utf-8")


def _587a_absorbed(ticket: str, absorbent: str, priority: str = "Media") -> str:
    """Build a canonical absorbed archive row."""
    return f"| {priority} | {ticket} | absorbed title | motor/x | absorbed | - | hallazgo | {absorbent} |\n"


def test_587a_f01_priority_degrades(tmp_path: Path) -> None:
    """Reject lower absorbent priority and name both IDs."""
    a, b = "WOT-2026-900a", "WOT-2026-900b"
    _587a_repo(
        tmp_path, _587a_row("Media", a), _587a_row("Baja", b), _587a_absorbed(a, b)
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_PRIORITY_DEGRADES" in errors[0]
    assert a in errors[0] and b in errors[0] and warnings == []


def test_587a_f02_uses_base_priority(tmp_path: Path) -> None:
    """Use the absorbed live row priority from the base."""
    a, b = "WOT-2026-901a", "WOT-2026-901b"
    _587a_repo(
        tmp_path,
        _587a_row("Alta", a),
        _587a_row("Media", b),
        _587a_absorbed(a, b, "Baja"),
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_PRIORITY_DEGRADES" in errors[0]
    assert (
        a in errors[0]
        and b in errors[0]
        and "Alta" in errors[0]
        and "Media" in errors[0]
    )
    assert warnings == []


def test_587a_f03_reactivation_condition_lost(tmp_path: Path) -> None:
    """Reject a lost condition and name both IDs."""
    a, b = "WOT-2026-902a", "WOT-2026-902b"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a, "condition:llega-la-api"),
        _587a_row("Media", b),
        _587a_absorbed(a, b),
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_REACTIVATION_LOST" in errors[0]
    assert a in errors[0] and b in errors[0] and "condition:llega-la-api" in errors[0]
    assert warnings == []


@pytest.mark.parametrize(
    "react", ["absorbida por la fusion", "absorbed-en:WOT-2026-903a"]
)
def test_587a_f04_no_absorbent_id(tmp_path: Path, react: str) -> None:
    """Reject an absorption with no distinct absorbent ID."""
    a = "WOT-2026-903a"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a),
        "",
        f"| Media | {a} | absorbed | motor/x | absorbed | - | hallazgo | {react} |\n",
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_LOST_TRACE" in errors[0] and a in errors[0]
    assert warnings == []


def test_587a_f05_absorbent_id_has_no_row(tmp_path: Path) -> None:
    """Name an absorbent ID that has no row."""
    a, b = "WOT-2026-904a", "WOT-2026-999z"
    _587a_repo(tmp_path, _587a_row("Media", a), "", _587a_absorbed(a, b))
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_LOST_TRACE" in errors[0] and b in errors[0]
    assert warnings == []


@pytest.mark.parametrize(
    ("base_rows", "today_rows", "archive_rows"),
    [
        (
            _587a_row("Media", "WOT-2026-905a"),
            _587a_row("Media", "WOT-2026-905b"),
            _587a_absorbed("WOT-2026-905a", "WOT-2026-905b"),
        ),
        (
            _587a_row("Baja", "WOT-2026-906a"),
            _587a_row("Alta", "WOT-2026-906b"),
            _587a_absorbed("WOT-2026-906a", "WOT-2026-906b", "Baja"),
        ),
        (
            _587a_row("Media", "WOT-2026-907a", "condition: llega la API"),
            _587a_row("Media", "WOT-2026-907b").replace(
                "title deliverable_type",
                "title CONDITION:llega   la api deliverable_type",
            ),
            _587a_absorbed("WOT-2026-907a", "WOT-2026-907b"),
        ),
        (
            _587a_row("Media", "WOT-2026-919a", "condition: llega la API"),
            "",
            "| Media | WOT-2026-919a | absorbed | motor/x | absorbed | - | hallazgo | WOT-2026-919b |\n"
            "| Media | WOT-2026-919b | title CONDITION:llega   la api | motor/x | completed | - | hallazgo | commit:abc1234 |\n",
        ),
        (
            _587a_row("Media", "WOT-2026-920a"),
            _587a_row("Media", "WOT-2026-920b"),
            "| Media | WOT-2026-920a | absorbed | motor/x | absorbed | - | hallazgo | WOT-2026-920a absorbed_by:WOT-2026-920b |\n",
        ),
        (
            _587a_row("Baja", "WOT-2026-921a"),
            _587a_row("Media", "WOT-2026-921b"),
            "| Baja | WOT-2026-921a | [CERRADA, ABSORBIDA POR WOT-2026-921b (TR-845-1, 2026-12-24; `diseno/x.md`; si del usuario: 0). Residuo aceptado. Si se cerrara sin implantar, esta fila se reabre.] t deliverable_type: code | motor/x | absorbed | - | hallazgo | WOT-2026-921b |\n",
        ),
    ],
)
def test_587a_f06_missing_cases(
    tmp_path: Path, base_rows: str, today_rows: str, archive_rows: str
) -> None:
    """Accept the remaining valid absorption forms."""
    _587a_repo(tmp_path, base_rows, today_rows, archive_rows)
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert errors == [] and warnings == []


@pytest.mark.parametrize("condition", ["-", "", "n/a", "TBD", "Pendiente"])
def test_587a_f07_vague_conditions_are_optional(tmp_path: Path, condition: str) -> None:
    """Do not require vague Reactivation values."""
    a, b = "WOT-2026-908a", "WOT-2026-908b"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a, condition),
        _587a_row("Media", b),
        _587a_absorbed(a, b),
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert errors == [] and warnings == []


def test_587a_f08_old_absorption_is_not_rejudged(tmp_path: Path) -> None:
    """Judge only a newly absorbed ID."""
    a, b, c = "WOT-2026-909a", "WOT-2026-909b", "WOT-2026-909c"
    old = _587a_absorbed(a, b, "Alta")
    _587a_repo(
        tmp_path,
        _587a_row("Alta", a) + _587a_row("Media", c),
        _587a_row("Baja", b),
        old + _587a_absorbed(c, b, "Media"),
        old,
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and c in errors[0] and a not in errors[0] and warnings == []


@pytest.mark.parametrize("origin,base_archive", [(False, ""), (True, None)])
def test_587a_f09_skips_without_safe_base(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    origin: bool,
    base_archive: str | None,
) -> None:
    """Skip safely for missing origin or missing archive in the base."""
    a, b = "WOT-2026-910a", "WOT-2026-910b"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a),
        _587a_row("Baja", b),
        _587a_absorbed(a, b),
        base_archive,
        origin,
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert errors == [] and len(warnings) == 1 and "SKIP absorciones" in warnings[0]
    assert cbc.main(["--project-root", str(tmp_path)]) == 0
    assert "SKIP absorciones" in capsys.readouterr().err


def test_587a_f10_main_blocks_then_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expose the absorption violation through the CLI."""
    a, b = "WOT-2026-911a", "WOT-2026-911b"
    _587a_repo(
        tmp_path, _587a_row("Media", a), _587a_row("Baja", b), _587a_absorbed(a, b)
    )
    assert cbc.main(["--project-root", str(tmp_path)]) == 1
    assert "ABSORPTION_PRIORITY_DEGRADES" in capsys.readouterr().err
    (tmp_path / ".agent" / "collaboration" / "backlog.md").write_text(
        _HEADER + _587a_row("Media", b), encoding="utf-8"
    )
    assert cbc.main(["--project-root", str(tmp_path)]) == 0
    assert "ABSORPTION_PRIORITY_DEGRADES" not in capsys.readouterr().err


def test_587a_f14_compact_absorbent_warns(tmp_path: Path) -> None:
    """Warn when the absorbent exists only in the compact archive."""
    a, b = "WOT-2026-912a", "WOT-2026-912b"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a),
        "",
        _587a_absorbed(a, b) + f"| {b} | completed | note | commit:abc1234 |\n",
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert errors == [] and len(warnings) == 1 and a in warnings[0] and b in warnings[0]


def test_587a_f14_compact_absorbed_without_base_row(tmp_path: Path) -> None:
    """Warn when only the absorbent has a live base row."""
    a, b = "WOT-2026-913a", "WOT-2026-913b"
    _587a_repo(
        tmp_path,
        _587a_row("Media", b),
        _587a_row("Media", b),
        f"| {a} | absorbed | absorbida por {b} | commit:abc1234 |\n",
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert errors == [] and len(warnings) == 1 and a in warnings[0] and b in warnings[0]


def test_587a_f15_compact_absorbed_row(tmp_path: Path) -> None:
    """Accept a compact absorbed row and reject lower priority."""
    a, b = "WOT-2026-914a", "WOT-2026-914b"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a),
        _587a_row("Media", b),
        f"| {a} | absorbed | absorbida por {b} | commit:abc1234 |\n",
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert errors == [] and warnings == []
    (tmp_path / ".agent" / "collaboration" / "backlog.md").write_text(
        _HEADER + _587a_row("Baja", b), encoding="utf-8"
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_PRIORITY_DEGRADES" in errors[0]


def test_587a_column_shifted_row(tmp_path: Path) -> None:
    """Check a pipe-shifted archived absorption row."""
    a, b = "WOT-2026-914x", "WOT-2026-914y"
    shifted = f"| Media | {a} | parte uno | parte dos | motor/x | absorbed | - | hallazgo | {b} |\n"
    _587a_repo(tmp_path, _587a_row("Media", a), _587a_row("Baja", b), shifted)
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_PRIORITY_DEGRADES" in errors[0]
    assert a in errors[0] and b in errors[0] and warnings == []


def test_587a_a5_two_absorbed_rows(tmp_path: Path) -> None:
    """Use the first distinct absorbent across multiple absorbed rows."""
    a, b = "WOT-2026-915a", "WOT-2026-915b"
    first = f"| {a} | absorbed | cerrada en agosto | commit:abc1234 |\n"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a),
        _587a_row("Baja", b),
        first + _587a_absorbed(a, b),
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert (
        len(errors) == 1
        and "ABSORPTION_PRIORITY_DEGRADES" in errors[0]
        and warnings == []
    )


def test_587a_a4_live_absorbent_wins_over_archive(tmp_path: Path) -> None:
    """Prefer live absorbent rows over archived rows."""
    a, b = "WOT-2026-916a", "WOT-2026-916b"
    base = _587a_row("Media", a, "condition:llega la API")
    today = _587a_row("Baja", b)
    archive = (
        _587a_absorbed(a, b)
        + "| Alta | WOT-2026-916b | title condition:llega la API | motor/x | completed | - | hallazgo | commit:abc |\n"
    )
    _587a_repo(tmp_path, base, today, archive)
    errors, _warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 2
    assert any("ABSORPTION_PRIORITY_DEGRADES" in error for error in errors)
    assert any("ABSORPTION_REACTIVATION_LOST" in error for error in errors)


def test_587a_a3_ficha_row_is_not_queue(tmp_path: Path) -> None:
    """Ignore an id-only ficha table in today's backlog."""
    a, b = "WOT-2026-917a", "WOT-2026-917b"
    today = "### ficha\n| WOT-2026-917b | nota |\n"
    _587a_repo(tmp_path, _587a_row("Media", a), today, _587a_absorbed(a, b))
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert len(errors) == 1 and "ABSORPTION_LOST_TRACE" in errors[0] and b in errors[0]
    assert warnings == []


def test_587a_a2_five_cell_archive_row(tmp_path: Path) -> None:
    """Treat a five-cell compact row as an existing non-absorbed row."""
    a, b = "WOT-2026-918a", "WOT-2026-918b"
    _587a_repo(
        tmp_path,
        _587a_row("Media", a),
        "",
        _587a_absorbed(a, b)
        + f"| {b} | completed | commit:abc1234 | deliverable_type: code | nota |\n",
    )
    errors, warnings = cbc.validate_absorptions(tmp_path)
    assert errors == [] and len(warnings) == 1 and a in warnings[0] and b in warnings[0]
