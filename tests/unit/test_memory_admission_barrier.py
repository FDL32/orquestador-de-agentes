"""Barrera de admision de `reconcile_portable_memory.py`.

Before: el script real y repos git temporales con `main`.
During: ejecuta el CLI por subproceso y lee el archive escrito.
After: fija que no se escribe sin nivel y ficha, que la ficha ata el texto y que
el dry-run imprime la jerarquia, los destinos, el barrido y los vecinos.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from tests.unit.test_reconcile_portable_memory import (
    OBS_REL,
    SCRIPT,
    _archive_rel,
    _invoke,
    _load,
    _make_worktree_pair,
    _obs,
    _obs_id,
    _project,
    _write,
)


HIERARCHY_REL = Path(".agent/rules/common/memory_hierarchy.md")


def _promote(canon: Path, *extra: str):
    base = [sys.executable, str(SCRIPT), "--source", str(canon)]
    return _invoke([*base, "--promote-id", "obs-uno", *extra])


def _setup(tmp_path: Path) -> tuple[Path, str]:
    canon, _ = _make_worktree_pair(tmp_path)
    _write(canon / OBS_REL, [_obs_id("obs-uno", "tema-uno", "WOT-2026-026f")])
    return canon, str(_project(canon))


def _ficha(stdout: str) -> str:
    found = re.search(r"\| ficha: ([0-9a-f]{12})", stdout)
    assert found, stdout
    return found.group(1)


def _written(canon: Path) -> list[dict]:
    return _load(canon / _archive_rel())


def _isolated_motor(tmp_path: Path) -> Path:
    """Crea un motor minimo para probar la ficha sin mutar el checkout real.

    Before: el checkout del test contiene los artefactos documentales de
        admision.
    During: copia esos artefactos a una raiz temporal.
    After: devuelve una raiz aislada cuyo ``memory_hierarchy.md`` puede cambiar
        entre el dry-run y ``--apply`` sin dejar cambios en el repositorio.
    """
    real_root = SCRIPT.parent.parent
    motor = tmp_path / "motor"
    for relative in (
        Path(".agent/rules/common/memory_hierarchy.md"),
        Path("prompts/memory_upload.md"),
    ):
        target = motor / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((real_root / relative).read_bytes())
    return motor


def _run_from_isolated_motor(module: object, motor: Path, args: list[str]) -> int:
    """Ejecuta el CLI importado resolviendo ``motor_root`` en ``motor``."""
    original_file = module.__file__
    module.__file__ = str(motor / "scripts" / "reconcile_portable_memory.py")
    try:
        return module.main(args)
    finally:
        module.__file__ = original_file


def test_dry_run_prints_hierarchy_levels_sweep_and_neighbours(tmp_path: Path) -> None:
    canon, project = _setup(tmp_path)
    _write(canon / _archive_rel("2026-01"), [_obs_id("obs-vieja", "tema-uno", "WOT-x")])

    r = _promote(canon, "--project-root", project)

    assert r.returncode == 0, r.stdout
    assert "===== JERARQUIA DE MEMORIA =====" in r.stdout
    assert "L1" in r.stdout and "observations.jsonl" in r.stdout
    assert "===== DESTINOS DE MEMORIA =====" in r.stdout
    assert "portable destino" in r.stdout
    assert "observations.2026-01.jsonl" in r.stdout
    assert "backlog.md" in r.stdout
    assert "archive:obs-vieja" in r.stdout
    assert "NIVEL: portable-destino" in r.stdout
    assert _written(canon) == []


def test_apply_without_sheet_writes_nothing(tmp_path: Path) -> None:
    canon, project = _setup(tmp_path)

    r = _promote(canon, "--project-root", project, "--apply")

    assert r.returncode == 1, r.stdout
    assert "no se escribe" in r.stdout
    assert _written(canon) == []


def test_apply_with_sheet_and_level_writes(tmp_path: Path) -> None:
    canon, project = _setup(tmp_path)
    ficha = _ficha(_promote(canon, "--project-root", project).stdout)

    r = _promote(
        canon, "--project-root", project, "--apply",
        "--nivel", "portable-destino", "--ficha", ficha,
    )  # fmt: skip

    assert r.returncode == 0, r.stdout
    assert [x["id"] for x in _written(canon)] == ["obs-uno"]


def test_wrong_level_is_rejected(tmp_path: Path) -> None:
    canon, project = _setup(tmp_path)
    ficha = _ficha(_promote(canon, "--project-root", project).stdout)

    r = _promote(
        canon, "--project-root", project, "--apply",
        "--nivel", "portable-motor", "--ficha", ficha,
    )  # fmt: skip

    assert r.returncode == 1, r.stdout
    assert _written(canon) == []


def test_text_edited_after_the_sheet_is_rejected(tmp_path: Path) -> None:
    canon, project = _setup(tmp_path)
    ficha = _ficha(_promote(canon, "--project-root", project).stdout)
    edited = _obs_id("obs-uno", "tema-uno", "WOT-2026-026f")
    edited["signal"] = "texto distinto del aprobado"
    _write(canon / OBS_REL, [edited])

    r = _promote(
        canon, "--project-root", project, "--apply",
        "--nivel", "portable-destino", "--ficha", ficha,
    )  # fmt: skip

    assert r.returncode == 1, r.stdout
    assert _written(canon) == []


@pytest.mark.parametrize("route", ["promote", "reconcile"])
def test_hierarchy_change_after_sheet_is_rejected_without_writing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """La ficha queda invalidada si cambia la jerarquia antes de ``--apply``.

    La parametrizacion cubre las dos rutas que calculan la ficha: la via curada
    ``_promote_one`` y la via automatica ``_reconcile_all``.
    """
    from scripts import reconcile_portable_memory as module

    monkeypatch.setattr(module, "validate_strict", lambda _root, _target: 0)
    canon, linked = _make_worktree_pair(tmp_path)
    motor = _isolated_motor(tmp_path)
    if route == "promote":
        source = canon
        _write(
            canon / OBS_REL,
            [_obs_id("obs-uno", "tema-uno", "WOT-2026-041j")],
        )
        args = [
            "--source",
            str(source),
            "--promote-id",
            "obs-uno",
            "--project-root",
            str(_project(source)),
        ]
    else:
        source = linked
        _write(linked / OBS_REL, [_obs("tema-uno", "WOT-2026-041j")])
        args = [
            "--source",
            str(source),
            "--project-root",
            str(_project(source)),
        ]

    dry_rc = _run_from_isolated_motor(module, motor, args)
    dry_out = capsys.readouterr().out
    assert dry_rc == 0, dry_out
    ficha = _ficha(dry_out)

    hierarchy = motor / HIERARCHY_REL
    hierarchy.write_text(
        hierarchy.read_text(encoding="utf-8") + "\nCambio entre ficha y apply.\n",
        encoding="utf-8",
    )
    before = _written(canon)

    apply_rc = _run_from_isolated_motor(
        module,
        motor,
        [
            *args,
            "--apply",
            "--nivel",
            "portable-destino",
            "--ficha",
            ficha,
        ],
    )
    apply_out = capsys.readouterr().out

    assert apply_rc == 1, apply_out
    assert "no se escribe" in apply_out, apply_out
    assert _written(canon) == before


def test_backlog_change_after_the_sheet_does_not_invalidate_it(tmp_path: Path) -> None:
    """La aprobacion y la escritura pueden estar separadas por un pipeline."""
    canon, project = _setup(tmp_path)
    ficha = _ficha(_promote(canon, "--project-root", project).stdout)
    backlog = Path(project) / ".agent" / "collaboration" / "backlog.md"
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + "| WOT-2026-002b | otra |\n",
        encoding="utf-8",
    )

    r = _promote(
        canon, "--project-root", project, "--apply",
        "--nivel", "portable-destino", "--ficha", ficha,
    )  # fmt: skip

    assert r.returncode == 0, r.stdout


def test_missing_backlog_fails_closed(tmp_path: Path) -> None:
    canon, _ = _setup(tmp_path)

    r = _promote(canon, "--project-root", str(tmp_path / "sin-backlog"), "--apply")

    assert r.returncode == 1, r.stdout
    assert "backlog" in r.stdout
    assert _written(canon) == []


def test_motor_destination_requires_motor_level(tmp_path: Path) -> None:
    canon, project = _setup(tmp_path)
    marker = canon / "scripts" / "reconcile_portable_memory.py"
    marker.parent.mkdir(parents=True)
    marker.write_text("# marca de motor\n", encoding="utf-8")

    r = _promote(canon, "--project-root", project)

    assert "NIVEL: portable-motor" in r.stdout, r.stdout


def test_the_same_lesson_in_two_copies_is_listed_once(tmp_path: Path) -> None:
    canon, project = _setup(tmp_path)
    old = [_obs_id("obs-vieja", "tema-uno", "WOT-x")]
    _write(canon / _archive_rel("2026-01"), old)
    _write(Path(project) / _archive_rel("2026-02"), old)

    r = _promote(canon, "--project-root", project)

    assert r.stdout.count("archive:obs-vieja") == 1, r.stdout


def test_distinct_archive_texts_with_same_label_keep_their_own_neighbour_text(
    tmp_path: Path,
) -> None:
    """Cada vecino del archive conserva su texto aunque comparta etiqueta."""
    from scripts import reconcile_portable_memory as module

    canon, _ = _make_worktree_pair(tmp_path)
    project = _project(canon)
    motor = _isolated_motor(tmp_path)
    first = _obs("architecture", "WOT-2026-041j")
    first["signal"] = "senal compartida texto primero"
    second = _obs("architecture", "WOT-2026-041k")
    second["signal"] = "senal compartida texto segundo"
    archive = canon / _archive_rel("2026-01")
    _write(archive, [first])

    _single_sheet, single_digest = module.admission_sheet(
        [{"id": "obs-candidato", "signal": "senal compartida"}],
        motor_root=motor,
        dest=canon,
        project_root=str(project),
    )
    _write(archive, [first, second])

    sheet, digest = module.admission_sheet(
        [{"id": "obs-candidato", "signal": "senal compartida"}],
        motor_root=motor,
        dest=canon,
        project_root=str(project),
    )

    assert digest == single_digest
    assert "archive:architecture\nsenal compartida texto primero" in sheet
    assert "archive:architecture#2\nsenal compartida texto segundo" in sheet
