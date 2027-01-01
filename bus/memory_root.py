#!/usr/bin/env python3
"""De donde se LEE la memoria del destino (WOT-2026-057c).

`bus.paired_destination.resolve_paired_destination` contesta «cual es la pareja
de este motor», y de esa respuesta dependen controles que autorizan escrituras:
no se toca. Este modulo contesta otra pregunta: si la pareja es un arbol de
trabajo de git, sus lecciones se quedan en el commit en que se creo; las vivas
estan en el checkout principal del mismo repositorio.

Solo lectura, sin red y sin lanzar git: el fichero `.git` de un arbol de trabajo
ya dice donde esta su repositorio.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from bus.paired_destination import resolve_paired_destination


_ARCHIVE_REL = Path(".agent") / "runtime" / "memory" / "archive"


@dataclass(frozen=True)
class MemoryRead:
    """Raiz configurada, raiz de la que se lee la memoria y aviso, si lo hay.

    ``configured`` sigue mandando en todo lo que no es memoria del destino
    (enlace con el motor, work_plan, roles). ``notice`` explica por que se lee
    la configurada cuando se esperaba leer la viva.
    """

    configured: Path
    read: Path
    notice: str = ""

    @property
    def redirected(self) -> bool:
        """True si la memoria se lee de una raiz distinta de la configurada."""
        return self.read != self.configured


def _pointer(path: Path, base: Path, prefix: str) -> Path | None:
    """Ruta que nombra un fichero puntero de git, o ``None`` si no se entiende.

    Before: ``path`` es el `.git` de un arbol (``prefix="gitdir: "``) o el
        `gitdir` de su registro (ruta pelada, ``prefix=""``).
    During: lee la primera linea; una ruta relativa se ancla en ``base``.
    After: ruta resuelta o ``None``. Puede lanzar OSError/ValueError.
    """
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    if not lines or not lines[0].startswith(prefix):
        return None
    target = lines[0][len(prefix) :].strip()
    return (base / target).resolve() if target else None


def _principal_checkout(tree: Path) -> tuple[Path | None, str]:
    """Checkout principal del repositorio de ``tree``: ``(raiz, motivo)``.

    Before: ``tree`` existe y su `.git` es un fichero.
    During: sigue el puntero a ``<repo>/.git/worktrees/<n>`` y exige el puntero
        de vuelta, que es lo que distingue un arbol suyo de un `.git` copiado.
    After: ``(raiz, "")`` o ``(None, motivo)``. Nunca lanza.
    """
    try:
        registry = _pointer(tree / ".git", tree, "gitdir: ")
        if registry is None:
            return None, "su fichero .git no se entiende"
        if registry.parent.name != "worktrees" or not registry.is_dir():
            return None, "su .git no lleva a un arbol de trabajo registrado"
        back = _pointer(registry / "gitdir", registry, "")
        if back != (tree / ".git").resolve():
            return None, "el registro de git no reconoce ese arbol"
        common = registry.parent.parent
        if common.name != ".git":
            return None, "el repositorio no tiene checkout principal"
        if not any((common.parent / _ARCHIVE_REL).glob("observations.*.jsonl")):
            return None, "el checkout principal no tiene archivo de lecciones"
        return common.parent, ""
    except (OSError, ValueError, RuntimeError) as exc:
        return None, f"su .git no se puede leer ({type(exc).__name__})"


def resolve_memory_read(configured: Path, motor: Path) -> MemoryRead:
    """Decidir de que raiz se lee la memoria de ``configured``.

    Before: ``configured`` es la raiz que el llamante ya habia elegido y
        ``motor``, el motor en marcha. Con una `AGENT_PROJECT_ROOT` puesta a
        mano el llamante NO pregunta aqui: esa raiz manda.
    During: solo cambia de raiz si ``configured`` es la PAREJA de ``motor`` y
        ademas un arbol de trabajo de git. Lee ficheros; ni red ni subprocesos.
    After: ``MemoryRead``; ante cualquier duda, la raiz configurada, con
        ``notice`` si se esperaba la viva. Nunca lanza.
    """
    same = MemoryRead(configured, configured)
    try:
        paired = resolve_paired_destination(motor)
        if paired is None or paired.resolve() != configured.resolve():
            return same
        if not (configured / ".git").is_file():
            return same
    except (OSError, ValueError, RuntimeError):
        return same
    principal, reason = _principal_checkout(configured)
    if principal is None:
        return MemoryRead(
            configured,
            configured,
            f"la memoria del destino se lee de la pareja, que puede ir atrasada: {reason}",
        )
    return MemoryRead(configured, principal)


__all__ = ["MemoryRead", "resolve_memory_read"]
