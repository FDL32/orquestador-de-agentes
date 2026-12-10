"""Tests del aviso pre-commit de frescura de suite (WOT-2026-026t).

Lo que pinean: el aviso aparece SOLO cuando es accionable (hay una suite verde
COMPLETA en el HEAD actual que este commit invalidaria) y NUNCA bloquea.

El caso fundacional (`test_avisa_cuando_hay_suite_verde_en_head`) reproduce la
secuencia medida el 2026-08-04: tres corridas de suite en una sesion porque cada
commit invalidaba la anterior, ~15 minutos tirados.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


_MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "check_suite_freshness.py"
)
_spec = importlib.util.spec_from_file_location("check_suite_freshness", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

_HEAD = "d9a4f96dbce9459b0a93aaaaaaaaaaaaaaaaaaaa"


def _write_last_run(tmp_path: Path, **overrides) -> Path:
    """last-run.json con una corrida COMPLETA y VERDE, salvo overrides."""
    data = {
        "status": "finished",
        "exit_code": 0,
        "level": "all",
        "args_mode": "default_discovery",
        "tested_commit_sha": _HEAD,
        "passed": 5438,
    }
    data.update(overrides)
    path = tmp_path / "last-run.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _git_repo(tmp_path: Path, name: str) -> tuple[Path, str]:
    """Create a minimal repository and return its root and HEAD."""
    root = tmp_path / name
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "marker.txt").write_text(name, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "marker.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
    )
    head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return root, head


def _write_root_last_run(root: Path, tested_commit_sha: str, **overrides) -> None:
    """Write a valid pytest-safe receipt below a temporary project root."""
    path = root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    path.parent.mkdir(parents=True)
    data = {
        "status": "finished",
        "exit_code": 0,
        "level": "all",
        "args_mode": "default_discovery",
        "tested_commit_sha": tested_commit_sha,
        "passed": 10,
    }
    data.update(overrides)
    path.write_text(json.dumps(data), encoding="utf-8")


def _run_cli(root: Path) -> subprocess.CompletedProcess[str]:
    """Run the production guard against a temporary project root."""
    return subprocess.run(
        [sys.executable, str(_MODULE_PATH), "--project-root", str(root)],
        capture_output=True,
        text=True,
    )


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """Apunta el guard al fixture y fija el HEAD, sin tocar el repo real."""

    def _apply(**overrides):
        monkeypatch.setattr(guard, "LAST_RUN", _write_last_run(tmp_path, **overrides))
        monkeypatch.setattr(guard, "_head", lambda: _HEAD)

    return _apply


class TestAvisaCuandoProcede:
    """El unico caso en que el aviso sirve para ahorrar trabajo."""

    def test_avisa_cuando_hay_suite_verde_en_head(self, wired, capsys):
        """Caso fundacional: suite verde en HEAD -> este commit la invalida.

        MUTACION ALCANZABLE: quitar la comparacion `tested == head` -> el guard
        calla y se repite la secuencia de 3 corridas que costo ~15 min.
        """
        wired()
        assert guard.main() == 0
        out = capsys.readouterr().out
        assert "AVISO" in out
        assert "5438 passed" in out, "el aviso cita la corrida que se pierde"
        assert "No bloquea" in out, "debe dejar claro que commitear es legitimo"


class TestNoAvisaCuandoNoProcede:
    """Ruido cero: un aviso que salta siempre se ignora siempre."""

    def test_sin_last_run_calla(self, monkeypatch, tmp_path):
        monkeypatch.setattr(guard, "LAST_RUN", tmp_path / "no-existe.json")
        assert guard.main() == 0

    def test_json_corrupto_calla(self, monkeypatch, tmp_path):
        p = tmp_path / "last-run.json"
        p.write_text("{roto", encoding="utf-8")
        monkeypatch.setattr(guard, "LAST_RUN", p)
        assert guard.main() == 0

    @pytest.mark.parametrize(
        ("campo", "valor"),
        [
            ("status", "started"),  # corrida en curso: aun no es un activo
            ("exit_code", 1),  # roja: no hay nada que perder
            ("level", "unit"),  # parcial: no es la canonica
            ("args_mode", "explicit_args"),  # filtrada (WOT-2026-044o)
        ],
    )
    def test_corrida_no_aprovechable_calla(self, wired, capsys, campo, valor):
        """Solo una corrida COMPLETA y VERDE es un activo que merezca aviso."""
        wired(**{campo: valor})
        assert guard.main() == 0
        assert capsys.readouterr().out == ""

    def test_suite_ya_desfasada_calla(self, wired, capsys):
        """Si ya estaba stale, el aviso llega tarde: no lo repitas.

        CONTROL NEGATIVO: sin esta rama el guard gritaria en CADA commit
        posterior, y un aviso constante se vuelve invisible.
        """
        wired(tested_commit_sha="0000000000000000000000000000000000000000")
        assert guard.main() == 0
        assert capsys.readouterr().out == ""

    def test_sin_git_calla(self, wired, monkeypatch, capsys):
        """git indisponible no debe impedir commitear."""
        wired()
        monkeypatch.setattr(guard, "_head", lambda: None)
        assert guard.main() == 0
        assert capsys.readouterr().out == ""


class TestNuncaBloquea:
    """Es telemetria accionable, no una barrera de correccion."""

    def test_exit_cero_en_todos_los_escenarios(self, wired):
        """MUTACION: devolver 1 al avisar -> obligaria a correr la suite entre
        cada par de commits, que es JUSTAMENTE el desperdicio que se evita.
        La barrera bloqueante ya existe y vive en `pre_handoff_guard`.
        """
        for override in ({}, {"status": "started"}, {"exit_code": 1}):
            wired(**override)
            assert guard.main() == 0


class TestProjectRootDestination:
    """The optional root must make the guard topology-aware without writes."""

    def test_project_root_reads_destination_head_and_receipt(self, tmp_path):
        """D1/m-01 and m-03: destination HEAD, not motor HEAD, is measured."""
        motor, motor_head = _git_repo(tmp_path, "motor")
        destination, destination_head = _git_repo(tmp_path, "destination")
        assert motor_head != destination_head
        _write_root_last_run(destination, destination_head)
        _write_root_last_run(motor, "0" * 40)

        result = _run_cli(destination)

        assert result.returncode == 0
        assert "AVISO" in result.stdout
        assert destination_head[:8] in result.stdout
        assert motor_head[:8] not in result.stdout

    def test_no_project_root_keeps_existing_motor_path_and_output(self, wired, capsys):
        """D1/m-02/D6: the legacy no-argument call remains unchanged."""
        wired()

        assert guard.main([]) == 0
        output = capsys.readouterr().out
        assert "AVISO" in output
        assert "5438 passed" in output

    @pytest.mark.parametrize(
        "overrides",
        [
            {"tested_commit_sha": "0" * 40},
            {"missing": True},
            {"corrupt": True},
            {"status": "started"},
            {"exit_code": 1},
            {"level": "unit"},
        ],
    )
    def test_destination_non_actionable_receipts_are_silent(self, tmp_path, overrides):
        """D3/D5/m-05: invalid, absent, corrupt, or stale receipts are quiet."""
        destination, head = _git_repo(tmp_path, "destination")
        receipt = destination / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
        if overrides.get("missing"):
            pass
        elif overrides.get("corrupt"):
            receipt.parent.mkdir(parents=True)
            receipt.write_text("{broken", encoding="utf-8")
        else:
            values = dict(overrides)
            values.pop("missing", None)
            tested_commit_sha = values.pop("tested_commit_sha", head)
            _write_root_last_run(destination, tested_commit_sha, **values)

        result = _run_cli(destination)

        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_simulated_destination_wrapper_and_missing_root_are_safe(self, tmp_path):
        """D2/D3/m-06: a resolved link works; absent infrastructure skips."""
        destination, head = _git_repo(tmp_path, "destination")
        link = destination / ".agent" / "config" / "motor_destination_link.json"
        link.parent.mkdir(parents=True)
        link.write_text(
            json.dumps({"repo_motor": str(_MODULE_PATH.parents[1])}), encoding="utf-8"
        )
        _write_root_last_run(destination, head)
        before = sorted(
            path.relative_to(destination).as_posix() for path in destination.rglob("*")
        )

        linked = _run_cli(destination)
        missing = _run_cli(tmp_path / "not-a-project")
        after = sorted(
            path.relative_to(destination).as_posix() for path in destination.rglob("*")
        )

        assert linked.returncode == 0
        assert "AVISO" in linked.stdout
        assert missing.returncode == 0
        assert missing.stdout == ""
        assert missing.stderr == ""
        assert before == after

    def test_wrong_motor_root_is_a_reachable_negative_control(self, tmp_path):
        """D4/m-03: passing the motor root misses the destination receipt."""
        motor, _ = _git_repo(tmp_path, "motor")
        destination, destination_head = _git_repo(tmp_path, "destination")
        _write_root_last_run(destination, destination_head)

        result = _run_cli(motor)

        assert result.returncode == 0
        assert result.stdout == ""
