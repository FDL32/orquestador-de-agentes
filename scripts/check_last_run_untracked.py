#!/usr/bin/env python3
"""Detect whether pytest-safe runtime files are tracked by Git.

Before (Precondiciones):
    - ``--project-root`` identifica un repositorio Git existente.
    - El path medido es ``.agent/runtime/pytest-safe/`` y sus descendientes.

During (Proceso y Recursos):
    - Ejecuta ``git ls-files`` sobre el repositorio indicado y examina solo
      las rutas versionadas bajo el directorio pytest-safe.
    - No comprueba el contenido de ``.gitignore`` ni usa la existencia física
      de los ficheros. Tampoco reimplementa ni toca la lectura de
      ``tested_commit_sha`` de ``agent_controller.py``.

After (Postcondiciones y Errores):
    - Exit 1 y una línea ``ERROR`` si hay alguna ruta trackeada.
    - Exit 0 y una línea de resumen si no hay ninguna ruta trackeada.
    - Exit 2 si Git no puede medir el repositorio indicado.
"""

# The executable and argument list are fixed by this guard's contract.
# ruff: noqa: S603, S607

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


RUNTIME_PREFIX = ".agent/runtime/pytest-safe/"


def find_tracked_runtime_files(project_root: Path) -> list[str]:
    """Return tracked paths below the pytest-safe runtime directory.

    Before: ``project_root`` must be a Git repository.
    During: ask Git for tracked paths below the canonical runtime directory.
    After: return normalized repository-relative paths; filesystem presence
    and ignore rules are intentionally not consulted.
    """
    result = subprocess.run(
        ["git", "-C", str(project_root), "ls-files", "--", RUNTIME_PREFIX],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "git ls-files fallo"
        raise RuntimeError(detail)
    return [line for line in result.stdout.splitlines() if line]


def main(argv: list[str] | None = None) -> int:
    """Run the tracked-runtime guard for one project root.

    Before: parse the external or local repository supplied by the caller.
    During: measure tracked pytest-safe paths with ``git ls-files``.
    After: print one summary line and return the guard verdict.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        tracked = find_tracked_runtime_files(args.project_root)
    except (OSError, RuntimeError) as exc:
        detail = str(exc)
        if "not a git repository" in detail.lower():
            print(f"NO MEDIDO: {args.project_root} no es un repositorio git")
        else:
            print(f"ERROR: no se pudo medir git ls-files: {exc}")
        return 2
    if tracked:
        print(f"ERROR: ruta pytest-safe trackeada: {tracked[0]}")
        return 1
    print("OK: no hay rutas trackeadas bajo .agent/runtime/pytest-safe/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
