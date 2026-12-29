#!/usr/bin/env python3
"""Poda por ANTIGUEDAD el scratch de sesiones del harness (tarea diaria o a mano).

QUE PODA Y QUE NO -- la distincion importa y se ha confundido antes:

- **SI**: el scratch que el HARNESS (Claude Code) crea por sesion bajo
  ``<TEMP>/claude/<proyecto>/<session-uuid>/`` (``scratchpad/`` + ``tasks/``).
  No lo crea el motor: medido 2026-08-25, ``grep`` de esa ruta sobre ``scripts/``
  da 0 hits. Es acumulacion normal de un directorio efimero que nadie poda.
- **NO**: la fuga de ``WOT-2026-059d``, que vive en la RAIZ del TEMP y la crean
  los tests del motor (``_make_repo`` + ``git init``). Esa NO se arregla podando
  -- se arregla limpiando en el propio test -- y este script no la toca.

QUIEN LO LLAMA: una tarea de Windows, cada dia, con la orden de
``docs/protocol/rotacion_disco_vuelo.md`` (m-06); el tick avisa si deja de acabar
bien. A mano sigue siendo ``--dry-run`` por defecto.

SEGURIDAD (las cuatro, deliberadas):
1. ``--dry-run`` ES EL DEFECTO. Borrar exige ``--apply`` explicito.
2. Exclusion por ``mtime``: una sesion tocada dentro de la ventana NO se poda.
   Cuenta cualquier fichero o carpeta de dentro, a cualquier hondura, y tambien
   su conversacion (``~/.claude*/projects/*/<uuid>.jsonl``). Se vuelve a mirar
   justo antes de borrar cada una. Un enlace no se sigue ni se borra como sesion.
3. Frontera dura: solo se borra bajo ``<TEMP>/claude/``, y solo directorios de
   profundidad 2 (``<proyecto>/<uuid>``). Cualquier ruta fuera de esa raiz aborta.
4. Con ``--flights-root``, las sesiones PAUSADA de los registros de vuelo no se
   tocan. Si un registro o una cuenta no se puede leer, no se borra nada y sale
   con rc 1; si pasa a mitad, no se borra ninguna mas.

Before: ``--root`` apunta al scratch del harness (o se deriva de ``TEMP``).
During: lista los directorios de sesion, filtra por ``mtime`` y, solo con
    ``--apply``, los borra con ``shutil.rmtree``. Sin ``--apply`` no escribe nada.
After: imprime el censo (total / candidatos / conservados) y, con ``--apply``,
    cuantos borro. Exit 0 aunque no haya nada que podar: no encontrar basura no
    es un fallo. Exit 1 si algo no se entiende, si fallan mas de las que se
    borran o si, con ``--apply``, no existe la raiz.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path


DEFAULT_DAYS = 7
_HARNESS_DIRNAME = "claude"
# Aqui guarda Claude las skills que usan las sesiones abiertas: no es un borrador.
_NOT_SESSIONS = "bundled-skills"
# Cada cuanto se vuelven a leer las pausas y las conversaciones mientras se borra.
REREAD_S = 60
# Lo que lanza un registro o una cuenta que no se entiende.
UNREADABLE = (OSError, ValueError, KeyError, TypeError, AttributeError)


def default_root() -> Path:
    """Raiz del scratch del harness, derivada del TEMP del sistema.

    NUNCA hardcodea una ruta de usuario: la deriva de ``tempfile.gettempdir()``,
    que respeta ``TEMP``/``TMP``. Si el harness cambiara de sitio, se pasa
    ``--root`` explicito.
    """
    return Path(tempfile.gettempdir()) / _HARNESS_DIRNAME


def session_dirs(root: Path) -> list[Path]:
    """Directorios de sesion: profundidad EXACTA 2 bajo ``root``.

    ``<root>/<proyecto>/<session-uuid>``. No desciende mas: el contenido de una
    sesion (``scratchpad/``, ``tasks/``) no se enumera aqui.
    """
    if not root.is_dir():
        return []
    out: list[Path] = []
    for proj in sorted(root.iterdir()):
        if not proj.is_dir():
            continue
        out.extend(sess for sess in sorted(proj.iterdir()) if sess.is_dir())
    return out


def is_stale(path: Path, cutoff_ts: float) -> bool:
    """True si ``path`` no se ha tocado desde ``cutoff_ts``.

    Usa el mtime MAS RECIENTE entre el propio directorio y sus hijos directos:
    un `scratchpad/` escrito hace un minuto mantiene VIVA la sesion aunque el
    directorio padre conserve un mtime viejo. Sin esto, la sesion que ejecuta el
    cierre podria auto-podarse.
    """
    try:
        newest = path.stat().st_mtime
        for child in path.iterdir():
            newest = max(newest, child.stat().st_mtime)
    except OSError:
        # No se pudo leer -> se CONSERVA. Un desconocido no es basura.
        return False
    return newest < cutoff_ts


def _inside(path: Path) -> Iterator[os.stat_result]:
    """Before: ``path`` es una carpeta.
    During: recorre todo lo de dentro sin seguir enlaces.
    After: entrega los datos de cada cosa; lo que no se puede leer lanza.
    """
    pending = [str(path)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                yield info
                if stat.S_ISDIR(info.st_mode) and not _is_link(info):
                    pending.append(entry.path)


def touched_inside(path: Path, cutoff_ts: float) -> bool:
    """Before: ``path`` es el scratch de una sesion que por arriba parece vieja.
    During: mira todo lo de dentro y para en lo primero reciente.
    After: ``True`` si hay algo reciente o algo que no se puede leer.
    """
    try:
        return any(info.st_mtime >= cutoff_ts for info in _inside(path))
    except OSError:
        return True


def _is_link(info: os.stat_result) -> bool:
    """Before: ``info`` viene de un ``stat`` que no sigue enlaces.
    During: mira el modo y, en Windows, la marca de punto de analisis.
    After: ``True`` para enlaces simbolicos y uniones.
    """
    marks = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(marks & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _folders(path: Path) -> list[Path]:
    """Before: ``path`` tiene que existir.
    During: lista sus carpetas.
    After: las devuelve en orden; si no se puede leer, lanza.
    """
    return sorted(item for item in path.iterdir() if item.is_dir())


def conversations(home: Path) -> dict[str, list[Path]]:
    """Before: ``home`` contiene una carpeta ``.claude*`` por cuenta.
    During: lista los nombres de sus conversaciones, sin abrir ninguna.
    After: devuelve todas las copias de cada id de sesion; lanza si una cuenta no
        se puede leer.
    """
    found: dict[str, list[Path]] = {}
    for account in _folders(home):
        if account.name.startswith(".claude") and "projects" in os.listdir(account):
            for project in _folders(account / "projects"):
                for item in project.iterdir():
                    if item.suffix == ".jsonl":
                        found.setdefault(item.stem, []).append(item)
    return found


def paused_projects(flights_root: Path) -> set[str]:
    """Before: ``flights_root`` contiene un registro de sesiones por vuelo.
    During: lee las filas PAUSADA y traduce su arbol al nombre de carpeta que
        usa Claude para sus conversaciones.
    After: devuelve esos nombres; lanza si algo no se entiende.
    """
    name = "session_registry.json"
    paths = [f / name for f in _folders(flights_root) if name in os.listdir(f)]
    if not paths:
        raise ValueError(f"sin registros de sesiones en {flights_root}")
    names = set()
    for path in paths:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))["sessions"]
        if not isinstance(rows, list):
            raise ValueError(f"registro sin lista de sesiones: {path}")
        for row in rows:
            if row["status"].strip().casefold().startswith("pausada"):
                tree = row["worktree"].strip().rstrip("/\\")
                if not tree:
                    raise ValueError(f"PAUSADA sin carpeta en {path}")
                names.add(re.sub(r"[^A-Za-z0-9]", "-", tree).casefold())
    return names


def _short_name(project: str) -> str:
    """Before: ``project`` es el nombre, en minusculas, de una carpeta de
        conversaciones.
    During: calcula la huella con que Claude nombra ahora la de sus borradores.
    After: devuelve sus 16 primeras letras.
    """
    return hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]


def in_use(
    path: Path, cutoff_ts: float, chats: dict[str, list[Path]], paused: set[str]
) -> bool:
    """Before: ``path`` es el scratch de una sesion.
    During: mira si es un enlace, si la sesion esta en pausa, todas las copias de
        su conversacion y lo de dentro.
    After: ``True`` si hay que conservarlo; ante la duda, ``True``.
    """
    project = path.parent.name.casefold()
    if project == _NOT_SESSIONS or project in paused:
        return True
    try:
        if _is_link(os.lstat(path.parent)) or _is_link(os.lstat(path)):
            return True
        for chat in chats.get(path.name, []):
            if chat.parent.name.casefold() in paused:
                return True
            if chat.stat().st_mtime >= cutoff_ts:
                return True
    except OSError:
        return True
    return is_recent(path, cutoff_ts)


def is_recent(path: Path, cutoff_ts: float) -> bool:
    """Before: ``path`` es el scratch de una sesion.
    During: primero mira por arriba, que es barato, y luego todo lo de dentro.
    After: ``True`` si algo se ha tocado o no se puede leer.
    """
    return not is_stale(path, cutoff_ts) or touched_inside(path, cutoff_ts)


def _writable_and_retry(function, target, info) -> None:
    """Before: ``rmtree`` no pudo con ``target``, quiza por solo lectura.
    During: si no pudo borrarlo, quita la marca, que Git pone en sus objetos, y
        repite una vez. Un enlace no se toca: cambiaria lo enlazado.
    After: borrado, o la excepcion sigue su camino.
    """
    if function not in (os.unlink, os.rmdir) or _is_link(os.lstat(target)):
        raise info[1]
    os.chmod(target, stat.S_IWRITE)
    function(target)


def _count_files(path: Path) -> int:
    """Numero de ficheros bajo ``path`` (recursivo). 0 si no se puede leer.

    Se usa para NOMBRAR las candidatas no vacias antes de borrar: un conteo
    agregado esconde la unica pregunta que importa.
    """
    try:
        return sum(stat.S_ISREG(info.st_mode) for info in _inside(path))
    except OSError:
        return 0


def _guard_inside_root(target: Path, root: Path) -> None:
    """Aborta si ``target`` no cuelga de ``root``. Frontera dura, no confianza."""
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise SystemExit(
            f"ABORTA: {target} esta FUERA de {root}; no se borra nada"
        ) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="prune_session_scratch",
        description=(
            "Poda por antiguedad el scratch de sesiones del harness. "
            "DRY-RUN por defecto: borrar exige --apply."
        ),
    )
    parser.add_argument(
        "--root",
        default=None,
        help="raiz del scratch (default: <TEMP>/claude, derivado de TEMP/TMP)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"conserva lo tocado en los ultimos N dias (default: {DEFAULT_DAYS})",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="BORRA de verdad. Sin este flag solo informa (dry-run).",
    )
    parser.add_argument(
        "--flights-root", type=Path, help="raiz de los vuelos: respeta sus PAUSADA"
    )
    parser.add_argument(
        "--libro", type=Path, help="JSONL donde se apunta cada pasada, buena o mala"
    )
    parser.add_argument(
        "--home", type=Path, default=Path.home(), help="donde estan las .claude*"
    )
    args = parser.parse_args(argv)

    if args.days < 1:
        print(
            "error: --days debe ser >= 1 (una ventana de 0 podaria lo vivo)",
            file=sys.stderr,
        )
        return 2

    if args.libro is not None and args.flights_root is None:
        print("error: --libro exige --flights-root", file=sys.stderr)
        return 2

    row = {"aplicado": args.apply, "borradas": 0, "fallidas": 0, "rc": 1}
    try:
        row["rc"] = _pass(args, row)
    finally:
        if args.libro is not None:
            row["ts"] = dt.datetime.now(dt.timezone.utc).isoformat()
            with args.libro.open("a", encoding="utf-8", newline="\n") as book:
                book.write(json.dumps(row, sort_keys=True) + "\n")
    return row["rc"]


def _protections(
    args: argparse.Namespace,
) -> tuple[set[str], dict[str, list[Path]]]:
    """Before: los argumentos ya son validos.
    During: lee las pausas y las conversaciones, y dice cuantas ha casado.
    After: devuelve ambas, las pausas con los dos nombres que usa Claude; lanza
        si algo no se entiende o, en la tarea diaria, si no hay ninguna
        conversacion: estaria mirando donde no es.
    """
    paused = paused_projects(args.flights_root) if args.flights_root else set()
    chats = conversations(args.home)
    if args.libro is not None and not chats:
        raise ValueError(f"sin conversaciones en {args.home}")
    known = {c.parent.name.casefold() for copies in chats.values() for c in copies}
    print(
        f"[prune-scratch] arboles en pausa={len(paused)} "
        f"con conversaciones={len(paused & known)}"
    )
    return paused | {_short_name(name) for name in paused}, chats


def _delete(
    stale: list[Path],
    root: Path,
    cutoff: float,
    args: argparse.Namespace,
    row: dict,
    paused: set[str],
    chats: dict[str, list[Path]],
) -> int:
    """Before: ``stale`` son las que nadie usaba al hacer el censo.
    During: vuelve a mirar cada una y borra las que siguen igual; cada
        ``REREAD_S`` segundos relee las pausas y las conversaciones.
    After: devuelve el rc y deja en ``row`` cuantas borro y cuantas fallaron.
    """
    read_at = time.time()
    for path in stale:
        _guard_inside_root(path, root)
        if time.time() - read_at >= REREAD_S:
            try:
                paused, chats = _protections(args)
            except UNREADABLE as exc:
                print(f"[prune-scratch] NO se borra mas: {exc!r}", file=sys.stderr)
                return 1
            read_at = time.time()
        if in_use(path, cutoff, chats, paused):
            continue
        try:
            shutil.rmtree(path, onerror=_writable_and_retry)
            row["borradas"] += 1
        except OSError as exc:
            row["fallidas"] += 1
            print(f"[prune-scratch] NO borrado {path}: {exc}", file=sys.stderr)

    print(f"[prune-scratch] borradas={row['borradas']} fallidas={row['fallidas']}")
    return 1 if row["fallidas"] > row["borradas"] else 0


def _pass(args: argparse.Namespace, row: dict) -> int:
    """Before: los argumentos ya son validos.
    During: censa, informa y, con ``--apply``, borra lo que sigue sin usarse.
    After: devuelve el rc y deja en ``row`` cuantas borro y cuantas fallaron.
    """
    root = Path(args.root) if args.root else default_root()
    if not root.is_dir():
        print(f"[prune-scratch] raiz inexistente: {root} (nada que podar)")
        return 1 if args.apply else 0

    if args.apply and args.flights_root is None:
        print("[prune-scratch] AVISO: sin --flights-root no se miran las pausas")
    cutoff = time.time() - args.days * 86400
    sessions = session_dirs(root)
    try:
        paused, chats = _protections(args)
    except UNREADABLE as exc:
        print(f"[prune-scratch] NO se borra nada: {exc!r}", file=sys.stderr)
        return 1
    stale = [p for p in sessions if not in_use(p, cutoff, chats, paused)]

    print(f"[prune-scratch] raiz: {root}")
    print(
        f"[prune-scratch] sesiones={len(sessions)} "
        f"candidatas(>{args.days}d)={len(stale)} conservadas={len(sessions) - len(stale)}"
    )

    # El conteo AGREGADO ocultaba la unica pregunta que importa antes de borrar:
    # ¿alguna candidata tiene contenido? Medido 2026-08-25 sobre 1.502 candidatas:
    # 4 tenian ficheros y una era un documento de trabajo de 13,7 KB. Un muestreo
    # de 200 dio 0/200: el agregado NO basta, hay que nombrarlas.
    with_files = [(p, _count_files(p)) for p in stale]
    with_files = [(p, n) for p, n in with_files if n > 0]
    if with_files:
        print(
            f"[prune-scratch] AVISO: {len(with_files)} candidata(s) NO estan vacias. "
            "Revisalas ANTES de --apply:"
        )
        for path, n_files in with_files:
            print(f"[prune-scratch]   {n_files} fichero(s): {path}")
    else:
        print("[prune-scratch] todas las candidatas estan vacias (0 ficheros)")

    if not args.apply:
        print(
            "[prune-scratch] DRY-RUN: no se ha borrado nada. Anade --apply para ejecutar."
        )
        return 0

    return _delete(stale, root, cutoff, args, row, paused, chats)


if __name__ == "__main__":
    raise SystemExit(main())
