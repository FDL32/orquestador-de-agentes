"""Pruebas de ejecucion en frio para scripts del motor.

Before: los scripts se lanzan desde un cwd ajeno, sin variables de entorno que
        amplien el import path.
During: las pruebas ejecutan la ruta absoluta productiva y cargan el catalogo
        como un script, sin invocar el bloque ``__main__`` del catalogo.
After: los cuatro entrypoints del ticket resuelven sus imports ``scripts.*``
       sin ``ModuleNotFoundError``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _cold_environment() -> dict[str, str]:
    """Before: the inherited process environment may contain import-path knobs.
    During: remove every variable that can add or replace Python search paths.
    After: return an environment suitable for a production cold-start probe.
    """
    environment = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONSAFEPATH", "PYTHONHOME"):
        environment.pop(name, None)
    return environment


def test_d4_scripts_start_from_external_cwd(tmp_path: Path) -> None:
    """Before: D4 entrypoints are run by absolute path from a foreign cwd.
    During: invoke each documented help path with a clean import environment.
    After: every entrypoint exits successfully without an import failure.
    """
    scripts = (
        ROOT / "scripts" / "batch_destination_controller.py",
        ROOT / "scripts" / "flight" / "migrate_archive_index.py",
        ROOT / "scripts" / "upgrade.py",
    )

    for script in scripts:
        result = subprocess.run(
            [sys.executable, str(script), "--help"],
            cwd=tmp_path,
            env=_cold_environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert result.returncode == 0, f"{script}: {result.stderr}"
        assert "ModuleNotFoundError" not in result.stderr


def test_catalog_loads_as_script_from_external_cwd(tmp_path: Path) -> None:
    """Before: the catalog loader is imported by absolute file path.
    During: reproduce script execution with ``scripts/`` as ``sys.path[0]`` and
        call only the deferred loader function.
    After: the loader resolves the motor package without ModuleNotFoundError.
    """
    script = ROOT / "scripts" / "check_ensemble_profile_catalog.py"
    probe = """
import importlib.util
import sys

script = sys.argv[1]
sys.path[0] = script.rsplit('\\\\', 1)[0].rsplit('/', 1)[0]
spec = importlib.util.spec_from_file_location('catalog_script', script)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.load_motor_config()
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(script)],
        cwd=tmp_path,
        env=_cold_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "ModuleNotFoundError" not in result.stderr
