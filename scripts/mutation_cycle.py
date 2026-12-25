#!/usr/bin/env python3
"""WOT-2026-040d/040l: ciclo de mutation seguro que restaura el arbol PRE-mutacion.

El ciclo historico ``aplicar mutante -> test cae -> revertir`` usaba
``git checkout <fichero>`` para revertir, que restaura a HEAD: si el FIX del
ticket aun no esta commiteado, ese checkout lo borra entero y el test sigue
cayendo por la razon equivocada (medido 2026-07-23, dos veces en el mismo
vuelo: FP-20260723b, tickets 039g y 039d -- hubo que re-aplicar los edits a
mano).

Este helper reemplaza ese revert por SNAPSHOT + RESTORE del working tree: hace
una copia byte a byte de los ficheros antes de la mutacion y los restaura
SIEMPRE al terminar el ciclo (en `finally`), de modo que el fix sin commitear y
cualquier otro cambio del working tree sobreviven intactos.

Python puede dar por valido un `.pyc` cuando coinciden el segundo de
modificacion y el tamano del fuente. Por eso, antes de ejecutar el comando y
despues de restaurar se borran los `.pyc` asociados a las rutas protegidas;
si alguno no se deja borrar, se avisa por stderr porque el resultado puede no
valer. Este ciclo no cubre los dos limites siguientes: si el comando ejecuta
primero el codigo bueno y luego escribe el mutante, la herramienta no lo ve;
si el comando cambia por su cuenta la carpeta de cache, tampoco.

CLI:

    python scripts/mutation_cycle.py -- ruta1 ruta2 -- comando con args

- Las rutas a proteger van ANTES del doble guion ``--``.
- El comando a ejecutar (la parada del ciclo donde el test debe caer) va
  DESPUES del doble guion ``--``.
- El helper: 1) fotografia las rutas, 2) ejecuta el comando con el rc real,
  3) en `finally` restaura las rutas, 4) propaga el rc del comando.

Exit codes:

- 0  -> el comando corrio y los ficheros quedaron restaurados.
- rc del comando si el comando fallo (>=1), propagado tal cual.
- 125 -> invocacion invalida, o snapshot fallido (no se llego a mutar nada).
- 126 -> RESTORE fallido: es el unico caso en que el arbol puede quedar
  sucio. Si ves un 126, revisa el working tree.
- 127 -> el comando NO SE PUDO LANZAR (convencion POSIX 'command not
  found'). El arbol SI quedo restaurado: el fallo es del comando, no de la
  ceremonia. Un 127 emitido POR EL COMANDO se propaga igual, tal cual.

Contract core exportable (testable sin CLI):
    snapshot(paths) -> dict[Path, bytes]
    restore(snapshot) -> None
    purge_pyc(paths) -> None
    run_cycle(snapshot, command) -> int   (propaga rc real, restaura en finally)
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import importlib.util
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path


# WOT-2026-040d: convencion POSIX. 127 = command not found (el comando no se
# pudo LANZAR). 126 queda reservado a un fallo REAL de la ceremonia del helper
# (restore roto), que es el unico caso en que el arbol puede quedar sucio.
EXIT_COMMAND_NOT_LAUNCHABLE = 127
EXIT_RESTORE_FAILED = 126


def snapshot(paths: Sequence[str | Path]) -> dict[Path, bytes]:
    """Copia byte a byte del working tree de `paths` ANTES de la mutacion.

    Before: cada ruta existe y es un fichero legible (o se lanza el error).
    During: lee los bytes crudos de cada ruta; sin escribir nada. No toca git.
    After: devuelve {path: bytes}. La copia es la unica fuente de verdad de que
        el FIX sin commitear sobreviva al ciclo.
    """
    snap: dict[Path, bytes] = {}
    for raw in paths:
        p = Path(raw)
        snap[p] = p.read_bytes()
    return snap


def restore(snapshot_set: dict[Path, bytes]) -> list[Path]:
    """Restaura el working tree a la copia pre-mutacion.

    Before: snapshot_set dictado por `snapshot`.
    During: reescribe los bytes originales en cada ruta (crea el padre si falta).
    After: devuelve la lista de rutas restauradas. Sin tocar git.
    """
    restored: list[Path] = []
    for path, data in snapshot_set.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        restored.append(path)
    return restored


def _unlink_pyc(path: Path) -> None:
    """Borra un candidato y convierte cualquier fallo en un aviso.

    Before: path es un candidato encontrado en la carpeta de cache de una
        ruta protegida.
    During: intenta desvincular solo path.
    After: path desaparece si existe; si ya fue borrado, `missing_ok=True`
        evita el aviso. Cualquier otro fallo se avisa y el ciclo continua.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(
            f"warning: no se pudo borrar el pyc {path}: {exc}; "
            "el resultado puede no valer",
            file=sys.stderr,
        )


def purge_pyc(paths: Sequence[str | Path]) -> None:
    """Borra los `.pyc` que corresponden exactamente a rutas Python.

    Before: paths contiene rutas protegidas; cada ruta se convierte a absoluta
        y solo las que terminan en `.py` se consideran.
    During: calcula la carpeta con `cache_from_source`, la lista sin
        recursion y desvincula solo los nombres que casan con `fnmatch.fnmatch`,
        el nombre escapado del modulo y `.*.pyc`.
    After: los fallos de listado no escapan; los de ausencia se ignoran y los
        demas se avisan por stderr. Las rutas no Python y los demas candidatos
        quedan intactos.
    """
    candidates: list[Path] = []
    for raw in paths:
        source = Path(raw).absolute()
        if source.suffix != ".py":
            continue
        cache_path = Path(importlib.util.cache_from_source(str(source)))
        pattern = f"{glob.escape(source.stem)}.*.pyc"
        try:
            candidates.extend(
                cache_path.parent / name
                for name in os.listdir(cache_path.parent)
                if fnmatch.fnmatch(name, pattern)
            )
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            print(
                f"warning: no se pudo listar la cache {cache_path.parent}: {exc}; "
                "el resultado puede no valer",
                file=sys.stderr,
            )
    for candidate in candidates:
        _unlink_pyc(candidate)


def run_cycle(
    snapshot_set: dict[Path, bytes],
    command: Sequence[str],
    *,
    cwd: str | Path | None = None,
) -> int:
    """Limpia cache, ejecuta la parada y RESTAURA SIEMPRE el snapshot.

    Before: snapshot_set capturado pre-mutacion; command no vacio.
    During: borra primero los `.pyc` protegidos, ejecuta `command` con
        `subprocess.run` (cwd opcional) y, en `finally`, restaura el snapshot y
        vuelve a borrar esos `.pyc`, tambien si `restore` falla. Sin tuberias:
        el rc que se lee es el del comando real, no el de un pipe.
    After: devuelve el rc del comando (>=0), o `EXIT_COMMAND_NOT_LAUNCHABLE`
        (127) si el comando NO SE PUDO LANZAR. Incluso si el comando falla o
        lanza, el working tree queda restaurado al estado pre-mutacion. El
        error de `restore` sigue subiendo a quien llama.

    WOT-2026-040d (follow-up del bucle L950): el fallo de LANZAMIENTO se captura
    AQUI, que es donde consta que el OSError vino de arrancar el proceso y no de
    restaurar. Antes subia hasta el `except OSError` de `main()`, cuyo mensaje
    culpaba al restore -- sobre un arbol que este mismo `finally` YA habia
    restaurado bien. Un helper que existe para proteger el fix sin commitear no
    puede decir "no se pudo restaurar" cuando si se restauro: induce justo la
    desconfianza que venia a eliminar.
    """
    try:
        purge_pyc(snapshot_set)
        try:
            proc = subprocess.run(list(command), cwd=str(cwd) if cwd else None)  # noqa: S603
        except OSError as exc:
            # NO es un fallo de la ceremonia: el comando no arranco. El `finally`
            # de abajo restaura igual, asi que el arbol queda limpio.
            print(
                f"error: no se pudo lanzar el comando {list(command)!r}: {exc}",
                file=sys.stderr,
            )
            return EXIT_COMMAND_NOT_LAUNCHABLE
        return proc.returncode
    finally:
        try:
            restore(snapshot_set)
        finally:
            purge_pyc(snapshot_set)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mutation_cycle",
        description=(
            "Ejecuta un ciclo de mutation y restaura SIEMPRE el working tree "
            "pre-mutacion (protege el fix sin commitear de un revert destructivo)."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # El primer `--` suele ser el marcador "fin de opciones" del CLI (argparse);
    # se descarta para que el separador real vuelo--comando sea el siguiente.
    if argv and argv[0] == "--":
        argv = argv[1:]
    try:
        sep = argv.index("--")
    except ValueError:
        print(
            "uso: mutation_cycle.py -- ruta1 ruta2 ... -- comando [args...]",
            file=sys.stderr,
        )
        return 125
    protected = argv[:sep]
    command = argv[sep + 1 :]
    if not protected:
        print("error: no hay rutas a proteger antes de '--'", file=sys.stderr)
        return 125
    if not command:
        print("error: no hay comando despues de '--'", file=sys.stderr)
        return 125
    try:
        snap = snapshot(protected)
    except OSError as exc:
        print(f"error: no se pudo fotografiar el working tree: {exc}", file=sys.stderr)
        return 125
    try:
        return run_cycle(snap, command)
    except OSError as exc:
        # Solo llega aqui un fallo REAL de restore: el de lanzamiento lo captura
        # `run_cycle` y devuelve EXIT_COMMAND_NOT_LAUNCHABLE (WOT-2026-040d).
        print(f"error: no se pudo restaurar el snapshot: {exc}", file=sys.stderr)
        return EXIT_RESTORE_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
