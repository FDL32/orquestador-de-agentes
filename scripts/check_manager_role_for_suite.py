#!/usr/bin/env python3
"""Gate declarativo para invocaciones de la suite completa.

La puerta permite una invocacion solo cuando ``SELFCHECK_EXEMPT_ENV`` o la
marca autodeclarada ``MANAGER_MARK_ENV`` contiene algun caracter no blanco.
La marca se hereda a los procesos hijos y evita la corrida accidental, pero no
es una identidad verificable ni impide una corrida deliberada. ``TURN.md`` ya
no autoriza ni bloquea: si se puede leer, solo se cita en el motivo.

Before: el caller entrega la raiz del proyecto y, opcionalmente, un mapping de
    entorno aislado para la evaluacion.
During: comprueba la exencion y la marca tras ``strip()``; consulta TURN.md
    unicamente para citar su fila ROL en un bloqueo.
After: devuelve ``(allowed, reason)``. Revoca la antigua autorizacion basada
    solo en ``ROL=MANAGER`` y conserva la exencion explicita del self-check.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path


TURN_RELPATH = Path(".agent") / "collaboration" / "TURN.md"
SELFCHECK_EXEMPT_ENV = "RUN_PYTEST_SAFE_SELFCHECK_EXEMPT"
MANAGER_MARK_ENV = "RUN_PYTEST_SAFE_MANAGER"

# Tolera el formato exacto que escribe update_turn_file():
# "| **ROL** | **{action["role"]}** |"
_ROLE_ROW_RE = re.compile(r"\|\s*\*\*ROL\*\*\s*\|\s*\*\*(?P<role>[^*|]+)\*\*\s*\|")


def read_turn_role(turn_path: Path) -> str | None:
    """El valor de la fila ``**ROL**`` de TURN.md, o ``None`` si ausente/no parseable.

    Before: ``turn_path`` puede existir o no, y si existe puede o no tener la
        fila ``**ROL**`` en el formato canonico, o contener bytes que no
        decodifican como UTF-8 valido.
    During: lee el fichero (UTF-8); aplica la regex de fila ROL.
    After: devuelve el valor crudo (sin recortar espacios internos mas alla de
        strip) o ``None`` si el fichero no existe, no se puede leer, no
        decodifica como UTF-8 o no contiene la fila. Nunca lanza.
    """
    try:
        content = turn_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _ROLE_ROW_RE.search(content)
    if not match:
        return None
    return match.group("role").strip()


def evaluate_role_gate(
    project_root: Path, env: Mapping[str, str] | None = None
) -> tuple[bool, str]:
    """Evalua la marca declarativa sin delegar autoridad a ``TURN.md``.

    Before: ``project_root`` identifica el proyecto y ``env`` puede ser un
        mapping de entorno de prueba; si falta, se usa ``os.environ``.
    During: permite solo una exencion no vacia o ``MANAGER_MARK_ENV`` no vacia.
        TURN.md se lee, si es legible, exclusivamente para informar su ROL.
    After: devuelve ``(True, motivo)`` para una marca/exencion valida y
        ``(False, motivo)`` en cualquier otro caso. ``ROL=MANAGER`` por si
        solo ya no autoriza; la marca autodeclarada evita accidentes, no es
        una prueba de identidad y se hereda a los procesos hijos.
    """
    active_env = os.environ if env is None else env
    if active_env.get(SELFCHECK_EXEMPT_ENV, "").strip():
        return True, (
            f"Exento via {SELFCHECK_EXEMPT_ENV}: invocacion desde el "
            "self-check del Builder (run_gates_dispatch.py)."
        )
    if active_env.get(MANAGER_MARK_ENV, "").strip():
        return True, (
            f"Permitido via marca autodeclarada {MANAGER_MARK_ENV}; "
            "la marca se hereda a los procesos hijos y evita corridas "
            "accidentales, pero no verifica identidad."
        )

    turn_path = Path(project_root) / TURN_RELPATH
    role = read_turn_role(turn_path) if turn_path.is_file() else None
    role_note = f" TURN.md informa ROL={role!r}; no decide." if role else ""
    return False, (
        f"BLOQUEADO: falta una exencion no vacia o la marca "
        f"{MANAGER_MARK_ENV}.{role_note} "
        f'PowerShell: $env:{MANAGER_MARK_ENV} = "manager"; '
        f"POSIX: export {MANAGER_MARK_ENV}=manager. "
        "Alternativa focal: python scripts/run_pytest_safe.py -- "
        "tests/unit/test_<fichero>.py"
    )
