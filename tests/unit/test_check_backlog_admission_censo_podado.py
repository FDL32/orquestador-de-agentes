"""Pruebas del censo podado de fichas de worktrees (WOT-2026-470).

Before: cada prueba crea un repositorio Git temporal y un worktree elegible.
During: ejecuta la misma CLI ``--check-ficha`` que usa produccion.
After: verifica que solo se excluyen los tres nombres de directorio
    contratados y que el resto del arbol mantiene el veredicto de colision.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts import check_backlog_admission as cba


TICKET = "WOT-2026-470"
FICHA = (
    "redactada_por: co\n"
    "carril: E\n"
    "| Clausula | Estado | Evidencia |\n"
    "|---|---|---|\n" + "".join(f"| L{i} | cumple | medida |\n" for i in range(1, 11))
)


def _git(cwd: Path, *args: str) -> None:
    """Ejecuta una operacion Git del fixture.

    Before: ``cwd`` pertenece al fixture temporal y ``args`` es una orden
        Git necesaria para preparar o retirar su worktree.
    During: ejecuta Git con salida capturada y exige exito.
    After: la operacion termina sin salida en el test o deja una excepcion
        diagnostica de ``subprocess``.
    """
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    """Crea un repositorio minimo con rama principal y ficha candidata.

    Before: ``tmp_path`` es un directorio temporal vacio.
    During: inicializa Git, configura la identidad de commit y escribe la
        ficha que se evaluara desde la rama principal.
    After: devuelve un repo cuya ficha candidata existe y cuyo HEAD es valido.
    """
    repo = tmp_path / "motor"
    (repo / ".agent" / "collaboration").mkdir(parents=True)
    _git(tmp_path, "init", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "builder@example.com")
    _git(repo, "config", "user.name", "Builder Test")
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
    ficha.write_text(FICHA, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _new_sibling(repo: Path, tmp_path: Path) -> Path:
    """Crea un worktree ``triaje/*`` que el censo debe inspeccionar.

    Before: ``repo`` es el repositorio principal del fixture.
    During: crea el worktree hermano desde el commit actual con una rama
        elegible para el censo de colisiones.
    After: devuelve el directorio del worktree listo para escribir archivos.
    """
    sibling = tmp_path / "triaje-sibling"
    _git(repo, "worktree", "add", "-b", "triaje/censo-podado", str(sibling))
    return sibling


@pytest.mark.parametrize(
    "relative",
    (
        Path(".agent/collaboration"),
        Path("tests/sandbox"),
        Path("docs"),
        Path("."),
    ),
)
def test_t03_censo_conserva_colisiones_fuera_de_directorios_podados(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    relative: Path,
) -> None:
    """t-03: detecta fichas duplicadas en todas las rutas no podadas."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = _init_repo(tmp_path)
    sibling = _new_sibling(repo, tmp_path)
    try:
        (sibling / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").unlink()
        duplicate_dir = sibling / relative
        duplicate_dir.mkdir(parents=True, exist_ok=True)
        duplicate = duplicate_dir / f"FICHA_{TICKET}.md"
        duplicate.write_text(FICHA, encoding="utf-8")

        ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])
        output = capsys.readouterr().out
    finally:
        _git(repo, "worktree", "remove", "--force", str(sibling))

    assert rc == 1
    assert "VEREDICTO: FICHA_ID_COLISION" in output
    assert str(duplicate) in output


@pytest.mark.parametrize("pruned", (".venv", ".git", "node_modules"))
def test_t01_t02_ficha_bajo_directorio_podado_no_cuenta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pruned: str,
) -> None:
    """t-01/t-02: no desciende bajo los tres nombres contratados."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = _init_repo(tmp_path)
    sibling = _new_sibling(repo, tmp_path)
    try:
        (sibling / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").unlink()
        duplicate = sibling / "nested" / pruned / "a" / "b" / f"FICHA_{TICKET}.md"
        duplicate.parent.mkdir(parents=True)
        duplicate.write_text(FICHA, encoding="utf-8")

        ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])
        output = capsys.readouterr().out
    finally:
        _git(repo, "worktree", "remove", "--force", str(sibling))

    assert rc == 0
    assert "VEREDICTO: FICHA_ID_COLISION" not in output


def test_t04_symlink_colgante_no_lanza_excepcion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """t-04: un symlink colgante no rompe el recorrido del worktree."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = _init_repo(tmp_path)
    sibling = _new_sibling(repo, tmp_path)
    try:
        (sibling / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").unlink()
        dangling = sibling / "dangling-directory"
        try:
            dangling.symlink_to(sibling / "missing-target", target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"el sistema no permite crear symlinks: {exc}")

        ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])
        output = capsys.readouterr().out
    finally:
        _git(repo, "worktree", "remove", "--force", str(sibling))

    assert rc == 0
    assert "VEREDICTO: FICHA_ID_COLISION" not in output
