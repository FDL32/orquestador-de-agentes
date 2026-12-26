"""Regression: WOT-2026-015g -- backlog contract gate in closeout-mode.

Background: check_backlog_contract.validate_backlog already detected terminal
tickets (completed/done/closed/absorbed) in the live backlog, but --session-close
never invoked it, so 4 sessions on 2026-06-27 closed green while the live queue
held 10 `completed` rows. This gate wires that detection into run_preflight_check
ONLY in closeout-mode, blocking the close until terminals are archived.

These tests are the barrier: a live backlog with a `completed` row in closeout
mode MUST fail; without the gate (or outside closeout) it must not.
"""

from __future__ import annotations

import ast
import inspect
import os
import textwrap
from pathlib import Path

import pytest
from scripts.prepush_check import run_backlog_contract_check


LIVE_HEADER = (
    "# Backlog (cola viva)\n\n## Vista rapida\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|---|---|---|---|---|---|---|---|\n"
)
ROW_PENDING = "| Alta | WOT-2026-900a | x deliverable_type: code | s | pending | - | session-test | - |\n"
ROW_COMPLETED = "| Alta | WOT-2026-901a | y deliverable_type: code | s | completed | - | session-test | - |\n"


def _write_backlog(root: Path, rows: str) -> None:
    p = root / ".agent" / "collaboration" / "backlog.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(LIVE_HEADER + rows, encoding="utf-8")


def _preflight_run_names() -> list[str]:
    """Return direct ``run_*`` calls declared by ``run_preflight_check``."""
    import scripts.prepush_check as pc

    tree = ast.parse(textwrap.dedent(inspect.getsource(pc.run_preflight_check)))
    return [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id.startswith("run_")
    ]


def _preflight_report_names(output: str) -> list[str]:
    """Extract top-level check names from the preflight report."""
    names = []
    for line in output.splitlines():
        if line.startswith(("[OK] ", "[FAIL] ", "[WARN] ")):
            name = line.split(" ", 1)[1]
            if name.endswith(" (informacional)"):
                name = name[: -len(" (informacional)")]
            names.append(name)
    return names


def test_clean_live_queue_passes(tmp_path: Path) -> None:
    """Solo estados vivos -> gate pasa."""
    _write_backlog(tmp_path, ROW_PENDING)
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is True
    assert result.is_blocking is True


def test_completed_in_live_queue_fails_and_blocks(tmp_path: Path) -> None:
    """BARRERA: un completed en cola viva bloquea el cierre (sin el gate, pasaria)."""
    _write_backlog(tmp_path, ROW_PENDING + ROW_COMPLETED)
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is True
    assert "WOT-2026-901a" in result.output
    assert "_archive" in result.output  # apunta a la accion correcta


def test_missing_backlog_does_not_block(tmp_path: Path) -> None:
    """Sin backlog.md no hay cola viva que validar -> no bloquea."""
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is True
    assert "skipped" in result.output.lower()


def test_preflight_closeout_mode_includes_gate(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """run_preflight_check en closeout_mode ejecuta el gate; sin el flag, no.

    Aislamos los otros gates (que tocan ruff/git/subprocess) para probar solo que
    el backlog gate se incluye/excluye segun closeout_mode y decide el exit code.
    """
    import scripts.prepush_check as pc

    # backlog con completed: en closeout-mode debe bloquear (exit 1)
    _write_backlog(tmp_path, ROW_COMPLETED)
    watched = run_backlog_contract_check(tmp_path)
    run_names = _preflight_run_names()
    watched_function = "run_backlog_contract_check"
    assert run_names, "run_preflight_check debe llamar algun run_*"
    assert watched_function in run_names

    def _stub(name: str):
        def replacement(*args, **kwargs):
            return pc.CheckResult(
                name=f"stub:{name}",
                passed=True,
                output="",
                is_blocking=True,
            )

        return replacement

    for fn in run_names:
        if fn != watched_function:
            monkeypatch.setattr(pc, fn, _stub(fn))

    allowed_names = {f"stub:{fn}" for fn in run_names if fn != watched_function} | {
        watched.name
    }

    assert pc.run_preflight_check(tmp_path, closeout_mode=True) == 1
    closeout_names = _preflight_report_names(capsys.readouterr().out)
    assert closeout_names
    assert set(closeout_names) <= allowed_names, (
        f"nombre sobra en el informe de closeout: {sorted(set(closeout_names) - allowed_names)}"
    )
    assert watched.name in closeout_names

    # fuera de closeout-mode, el gate de backlog NO corre -> exit 0
    assert pc.run_preflight_check(tmp_path, closeout_mode=False) == 0
    normal_names = _preflight_report_names(capsys.readouterr().out)
    assert normal_names
    assert set(normal_names) <= allowed_names, (
        f"nombre sobra en el informe normal: {sorted(set(normal_names) - allowed_names)}"
    )
    assert watched.name not in normal_names


def test_closeout_gate_catches_archived_row_with_live_state(tmp_path: Path) -> None:
    """WOT-2026-026t: el gate de closeout ve la fuga INVERSA, no solo la evidente.

    El caso evidente (un estado terminal en la cola viva) ya lo cubria
    `validate_backlog`. El inverso -- una fila ARCHIVADA que conserva estado vivo,
    o sea trabajo pendiente guardado como historia -- lo detecta
    `validate_archive_states`, y esa funcion se entrego cableada SOLO en la CLI:
    el camino de `--session-close` (el automatizado, donde importa) no la
    invocaba. Lo caso una pasada adversarial externa.

    MUTACION ALCANZABLE: quitar `validate_archive_states(project_root)` de
    `run_backlog_contract_check` -> este test pasa a VERDE con la fila rota, que
    es exactamente el falso verde que el ticket cierra.
    """
    import scripts.prepush_check as pc

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    # Cola viva bien formada y VACIA de terminales: el defecto no esta aqui.
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    # La fuga: archivada pero todavia `pending`.
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Media | WOT-2026-0B1B | titulo | motor/scope | pending | - | origen | - |\n",
        encoding="utf-8",
    )

    result = pc.run_backlog_contract_check(tmp_path)

    assert result.passed is False, "el gate de closeout debe BLOQUEAR la fuga inversa"
    assert result.is_blocking is True
    assert "NON-terminal state 'pending'" in result.output


def test_closeout_gate_catches_terminal_row_without_landing_evidence(
    tmp_path: Path,
) -> None:
    """WOT-2026-054b: CUARTA vez el mismo patron -- guard escrito, guard sin cablear.

    `validate_archive_landing_evidence` se entrego SOLO en la CLI standalone:
    `run_backlog_contract_check` importaba cuatro validadores y este no estaba
    entre ellos, asi que el contrato de landing evidence era una NORMA, no una
    barrera -- literalmente la leccion que el docstring de esa funcion dice
    haber aprendido ya tres veces. Lo caso la lente-lector-FS de un bucle de
    gobierno de 4 lentes (2026-08-14).

    MUTACION ALCANZABLE: quitar `validate_archive_landing_evidence(project_root)`
    de `run_backlog_contract_check` -> este test pasa a VERDE con la fila sin
    evidencia, que es el falso verde que el ticket cierra.
    """
    import scripts.prepush_check as pc

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    # Fila NUEVA (id fuera del censo legacy) archivada como terminal SIN aterrizaje.
    (collab / "_archive" / "backlog_done.md").write_text(
        "| Media | WOT-2026-0C1C | titulo | motor/scope | completed | - | origen | - |\n",
        encoding="utf-8",
    )

    result = pc.run_backlog_contract_check(tmp_path)

    assert result.passed is False, "una fila terminal sin aterrizaje debe BLOQUEAR"
    assert result.is_blocking is True
    assert "WOT-2026-0C1C" in result.output
    assert "no landing evidence" in result.output


def test_closeout_gate_exempts_censused_legacy_row(tmp_path: Path) -> None:
    """WOT-2026-054b: el baseline legacy exime, pero SOLO el par (id, celda) censado.

    Las 86 filas historicas sin aterrizaje se congelaron por PAR -- forma dict de
    `_ARCHIVE_ARITY_LEGACY_BASELINE`, no frozenset de ids -- porque un id pelado
    eximiria ese ticket PARA SIEMPRE: reescribir la fila con otra ausencia
    distinta pasaria en silencio. Este test pinea ambas mitades del contrato.
    """
    import scripts.check_backlog_contract as cbc
    import scripts.prepush_check as pc

    censused_id, _censused_cell = next(
        (k, v) for k, v in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items() if v == "-"
    )

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    archive = collab / "_archive" / "backlog_done.md"

    # Build complete archive with ALL baseline entries (prose + dash)
    rows = []
    for tid, val in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items():
        rows.append(f"| Media | {tid} | t | motor/s | completed | - | origen | {val} |")

    # (a) el par censado EXACTO -> exento.
    archive.write_text("\n".join(rows) + "\n", encoding="utf-8")
    assert pc.run_backlog_contract_check(tmp_path).passed is True

    # (b) MISMO id, celda REESCRITA a otra ausencia -> el baseline NO lo cubre.
    rewritten_rows = []
    for tid, val in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items():
        cell = "pendiente" if tid == censused_id else val
        rewritten_rows.append(
            f"| Media | {tid} | t | motor/s | completed | - | origen | {cell} |"
        )
    archive.write_text("\n".join(rewritten_rows) + "\n", encoding="utf-8")
    result = pc.run_backlog_contract_check(tmp_path)
    assert result.passed is False, "cambiar la celda censada debe expulsar del baseline"
    assert censused_id in result.output


# ---------------------------------------------------------------- WOT-2026-054u


def test_prose_preservation_catches_destroyed_prose(tmp_path: Path) -> None:
    """WOT-2026-054u DoD-1: celda con prosa -> commit:<sha> pelado = ROJO.

    The test archive contains ONLY the target row; other censused rows are
    absent and also produce errors. We verify the TARGET error is present
    (the 'destroyed' variant, not just 'missing').
    """
    import scripts.check_backlog_contract as cbc

    prose_id = next(
        k
        for k, v in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items()
        if v != "-" and not v.startswith("<!--")
    )

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    # Prosa DESTRUIDA: solo commit:<sha>
    (collab / "_archive" / "backlog_done.md").write_text(
        f"| Media | {prose_id} | t | motor/s | completed | - | origen | commit:abc1234 |\n",
        encoding="utf-8",
    )
    errors = cbc.validate_archive_prose_preservation(tmp_path)
    # Target error: prose destroyed (not just missing)
    destroyed = [e for e in errors if "destroyed" in e and prose_id in e]
    assert len(destroyed) == 1, (
        f"prose destruction must produce exactly 1 error, got {len(destroyed)}"
    )


def test_prose_preservation_passes_with_intact_prose(tmp_path: Path) -> None:
    """WOT-2026-054u DoD-2: prosa intacta = VERDE.

    Builds a complete archive with ALL prose entries from the baseline so
    the validator has nothing to complain about.
    """
    import scripts.check_backlog_contract as cbc

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    # Build archive with ALL prose entries from the baseline
    rows = []
    for tid, val in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items():
        rows.append(f"| Media | {tid} | t | motor/s | completed | - | origen | {val} |")
    (collab / "_archive" / "backlog_done.md").write_text(
        "\n".join(rows) + "\n", encoding="utf-8"
    )
    errors = cbc.validate_archive_prose_preservation(tmp_path)
    assert errors == [], f"prosa intacta no debe producir errores, got {errors}"


def test_prose_preservation_mutation_with_teeth(tmp_path: Path) -> None:
    """WOT-2026-054u DoD-3: invertir condicion (in->not in) -> test 1 ROJO, test 2 VERDE.

    Uses a complete archive to isolate the target row's behavior.
    """
    import scripts.check_backlog_contract as cbc

    prose_id = next(
        k
        for k, v in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items()
        if v != "-" and not v.startswith("<!--")
    )

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )

    def _build_archive(
        overwrite_id: str | None = None, overwrite_val: str = ""
    ) -> None:
        rows = []
        for tid, val in cbc._LANDING_EVIDENCE_LEGACY_BASELINE.items():
            cell = overwrite_val if tid == overwrite_id else val
            rows.append(
                f"| Media | {tid} | t | motor/s | completed | - | origen | {cell} |"
            )
        (collab / "_archive" / "backlog_done.md").write_text(
            "\n".join(rows) + "\n", encoding="utf-8"
        )

    # Escenario 1: prosa destruida en 1 fila -> al menos 1 error "destroyed"
    _build_archive(overwrite_id=prose_id, overwrite_val="commit:abc1234")
    errors_with_destroyed = cbc.validate_archive_prose_preservation(tmp_path)
    destroyed = [e for e in errors_with_destroyed if "destroyed" in e and prose_id in e]
    assert len(destroyed) == 1

    # Escenario 2: prosa intacta -> 0 errores
    _build_archive()  # all intact
    errors_with_intact = cbc.validate_archive_prose_preservation(tmp_path)
    assert errors_with_intact == []


def test_prose_preservation_real_archive(tmp_path: Path) -> None:
    """WOT-2026-054u DoD-4: universo real -> 0 errores (las 20 celdas estan intactas)."""
    import scripts.check_backlog_contract as cbc

    # WOT-2026-054u / hallazgo del MANAGER_REVIEW L907 (BA10, [MEDIO]): la primera
    # version hardcodeaba la ruta absoluta del workspace de UNA maquina. Este fichero
    # es del motor PORTABLE: en cualquier otro destino la ruta no existe, el test hace
    # `skip` en silencio y el DoD-4 (universo real) deja de medirse -- un SKIP no es un
    # verde. Se resuelve por topologia, con el mismo orden de precedencia que el resto
    # del motor (`AGENT_PROJECT_ROOT` -> link motor<->destino) y nunca por ruta literal.
    destino: Path | None = None
    env_root = os.environ.get("AGENT_PROJECT_ROOT")
    if env_root and Path(env_root).is_dir():
        destino = Path(env_root)
    else:
        try:
            from scripts.destination_context import resolve_motor_link

            link = resolve_motor_link(Path(__file__).resolve().parents[1])
            candidate = (link or {}).get("destination_root")
            if candidate and Path(candidate).is_dir():
                destino = Path(candidate)
        except Exception:
            destino = None

    if destino is None:
        pytest.skip("no destino resuelto (AGENT_PROJECT_ROOT / motor_destination_link)")

    real_archive = destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    if not real_archive.exists():
        pytest.skip("real archive not available")

    collab = tmp_path / ".agent" / "collaboration"
    (collab / "_archive").mkdir(parents=True)
    (collab / "_archive" / "backlog_done.md").write_bytes(real_archive.read_bytes())
    (collab / "backlog.md").write_text(
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    errors = cbc.validate_archive_prose_preservation(tmp_path)
    assert errors == [], (
        f"real archive must produce 0 errors, got {len(errors)}: {errors}"
    )


# ---------------------------------------------------------------------------
# WOT-2026-058x: el recibo `validadas/saltadas` que WOT-2026-052a anadio vive
# SOLO en el `main()` del CLI. El camino AUTOMATICO -- este gate, cableado en el
# closeout -- importa los seis `validate_*` y NO el censo, asi que su
# `passed=True` vuelve a significar "valide lo que se que puedo validar" sin
# declarar cuanto quedo fuera. Misma familia que la leccion que el docstring de
# `run_backlog_contract_check` ya cita cuatro veces ("un guard que nadie invoca
# es una NORMA, no una barrera"), aplicada aqui no al guard sino a su RECIBO.
# DoD: (a) el camino automatico OBTIENE y DECLARA el par; (b) si hay filas
# saltadas las NOMBRA, SIN cambiar su caracter no-bloqueante (052a fijo
# WARN-nunca-ERROR y esta ficha no lo revisa); (c) MUTATION que aisla; (d)
# CONTROL NEGATIVO: ningun arbol limpio se vuelve rojo.
# ---------------------------------------------------------------------------

ROW_NON_CANONICAL = (
    "| Media | WOT-2026-STATE-RECON-A | z deliverable_type: code | s | pending "
    "| - | session-test | - |\n"
)


def test_058x_closeout_declares_the_census_pair(tmp_path: Path) -> None:
    """DoD (a): el camino automatico DECLARA la cobertura, de modo que un
    `passed=True` sea legible como cobertura declarada y no como total."""
    _write_backlog(tmp_path, ROW_PENDING)
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is True
    assert "validadas=" in result.output, (
        "el closeout debe declarar el par del censo; sin el, passed=True no "
        "distingue 'valide todo' de 'valide lo que supe ver': " + result.output
    )
    assert "saltadas=" in result.output, result.output


def test_058x_closeout_names_the_skipped_rows(tmp_path: Path) -> None:
    """DoD (b): una fila Prioridad-led con id no canonico se NOMBRA (igual que
    en el CLI) y NO cambia el veredicto -- sigue siendo WARN, nunca ERROR."""
    _write_backlog(tmp_path, ROW_PENDING + ROW_NON_CANONICAL)
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is True, (
        "una fila no canonica es WARN, nunca ERROR: el DoD de 052a lo fijo y "
        "esta ficha NO lo revisa: " + result.output
    )
    assert result.is_blocking is True
    assert "WOT-2026-STATE-RECON-A" in result.output, (
        "si hay filas saltadas, el CheckResult las NOMBRA: " + result.output
    )
    assert "saltadas=1" in result.output, result.output


def test_058x_clean_tree_verdict_unchanged(tmp_path: Path) -> None:
    """DoD (d) CONTROL NEGATIVO: un backlog SIN filas saltadas da el mismo
    veredicto que antes del cableado. Ningun arbol limpio se vuelve rojo."""
    _write_backlog(tmp_path, ROW_PENDING)
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is True
    assert result.is_blocking is True
    assert "saltadas=0" in result.output, result.output
    # El veredicto legado sobrevive: sigue afirmando que el contrato se cumple.
    assert "live queue contract holds" in result.output, result.output


def test_058x_census_does_not_mask_a_real_violation(tmp_path: Path) -> None:
    """CONTROL NEGATIVO 2: anadir el censo no debe tragarse una violacion real.
    Un `completed` en cola viva sigue bloqueando el cierre."""
    _write_backlog(tmp_path, ROW_PENDING + ROW_COMPLETED)
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is True
    assert "WOT-2026-901a" in result.output


def _587a_prepush_row(priority: str, ticket: str, react: str = "-") -> str:
    """Build a canonical row for the prepush absorption regression."""
    return f"| {priority} | {ticket} | title deliverable_type: code | motor/x | pending | - | session-test | {react} |\n"


def _587a_prepush_repo(tmp_path: Path, b_priority: str) -> None:
    """Create a real git base and mutate the working tree."""
    import json
    import subprocess

    cfg = tmp_path / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": "WOT"}), encoding="utf-8"
    )
    collab = tmp_path / ".agent" / "collaboration"
    archive = collab / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    a, b = "WOT-2026-920a", "WOT-2026-920b"
    (collab / "backlog.md").write_text(
        LIVE_HEADER + _587a_prepush_row("Media", a), encoding="utf-8"
    )
    (archive / "backlog_done.md").write_text("# archive\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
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
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    (collab / "backlog.md").write_text(
        LIVE_HEADER + _587a_prepush_row(b_priority, b), encoding="utf-8"
    )
    (archive / "backlog_done.md").write_text(
        f"| Media | {a} | absorbed title | motor/x | absorbed | - | hallazgo | {b} |\n",
        encoding="utf-8",
    )


def test_587a_f11_prepush_blocks_and_then_passes(tmp_path: Path) -> None:
    """Wire the absorption violation into the closeout gate."""
    _587a_prepush_repo(tmp_path, "Baja")
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is False and result.is_blocking is True
    assert "ABSORPTION_PRIORITY_DEGRADES" in result.output
    backlog = tmp_path / ".agent" / "collaboration" / "backlog.md"
    backlog.write_text(
        LIVE_HEADER + _587a_prepush_row("Media", "WOT-2026-920b"), encoding="utf-8"
    )
    assert run_backlog_contract_check(tmp_path).passed is True


def test_587a_compact_warning_reaches_prepush_output(tmp_path: Path) -> None:
    """Expose a non-blocking compact warning without a live absorbent row."""
    _587a_prepush_repo(tmp_path, "Media")
    backlog = tmp_path / ".agent" / "collaboration" / "backlog.md"
    backlog.write_text(LIVE_HEADER, encoding="utf-8")
    archive = tmp_path / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    archive.write_text(
        "| Media | WOT-2026-920a | absorbed title | motor/x | absorbed | - | hallazgo | WOT-2026-920b |\n"
        "| WOT-2026-920b | completed | nota | commit:abc1234 |\n",
        encoding="utf-8",
    )
    result = run_backlog_contract_check(tmp_path)
    assert result.passed is True
    assert "WARN absorcion" in result.output
    assert "WOT-2026-920a" in result.output and "WOT-2026-920b" in result.output


def test_587a_imports_absorptions_in_both_import_branches() -> None:
    """Keep package and standalone import branches symmetric."""
    import ast
    import inspect

    import scripts.prepush_check as pc

    tree = ast.parse(textwrap.dedent(inspect.getsource(pc.run_backlog_contract_check)))
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module
        and node.module.endswith("check_backlog_contract")
    ]
    assert len(imports) == 2
    assert all(
        any(alias.name == "validate_absorptions" for alias in node.names)
        for node in imports
    )
