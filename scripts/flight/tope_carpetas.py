"""Tope de carpetas de trabajo del vuelo: cuenta, avisa y frena. Sin git y sin red.

Before: el repositorio comun tiene, o no, una entrada por carpeta en ``worktrees``.
During: solo lee nombres de carpeta, el registro de sesiones y el libro de pasadas.
After: devuelve cuentas y textos; nunca crea, mueve ni borra nada.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path


AVISO = 230
FRENO = 300
HORAS_AVISO = 3
HORAS_URGENTE = 24
# Desde esta fecha se vigilan las pasadas de la retirada automatica.
VIGILA_PASADAS_DESDE = "2027-01-05"
PASADAS = Path("D:/flight_archive/worktrees/barridos.jsonl")
# Lo mismo para la poda diaria de borradores de sesion.
HORAS_BORRADORES = 48
VIGILA_BORRADORES_DESDE = "2027-01-08"
PODAS = Path("D:/flight_archive/worktrees/borradores.jsonl")
# Lo que rota y lo que se copia en D: clave, libro, horas y tarea de Windows.
VIGILA_ARCHIVO_DESDE = "2027-01-12"
ARCHIVO = (
    ("archivo-rotacion", "rotacion.jsonl", 48, "Rotacion del archivo en D"),
    ("archivo-copia", "copias.jsonl", 48, "Copia nocturna en D"),
    ("archivo-opencode", "opencode.jsonl", 48, "Rotacion de la base de opencode"),
)
SIN_TOPE = frozenset({"co", "supervisora"})
REMEDIO = "retira las de sesiones cerradas: docs/protocol/rotacion_disco_vuelo.md, m-06"


def contar(git_comun: Path) -> int:
    """Before: ``git_comun`` es la carpeta comun de Git.
    During: cuenta las entradas de ``worktrees``; si no existe, no hay ninguna.
    After: devuelve el numero; un error de lectura se propaga.
    """
    try:
        with os.scandir(Path(git_comun) / "worktrees") as filas:
            return sum(1 for fila in filas if fila.is_dir())
    except FileNotFoundError:
        return 0


def _clave(ruta: object) -> str | None:
    """Before: ``ruta`` viene de un JSON y puede no ser texto.
    During: normaliza barras y mayusculas sin tocar el disco.
    After: devuelve una clave comparable o ``None``.
    """
    if not isinstance(ruta, str) or not ruta.strip():
        return None
    return os.path.normcase(os.path.normpath(ruta.strip()))


def reutiliza(entrada: object, vuelo: Path) -> bool:
    """Before: ``entrada`` son los argumentos de un lanzamiento.
    During: busca su carpeta entre las que ya tuvo alguna sesion registrada.
    After: devuelve ``True`` solo si va a una carpeta ya conocida.
    """
    if not isinstance(entrada, dict):
        return False
    modo = entrada.get("workspaceStrategy")
    if not isinstance(modo, dict) or modo.get("type") != "existing_worktree":
        return False
    clave = _clave(modo.get("worktreePath"))
    if clave is None:
        return False
    try:
        datos = json.loads((vuelo / "session_registry.json").read_text("utf-8"))
        return any(_clave(fila.get("worktree")) == clave for fila in datos["sessions"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def freno(puesto: str, entrada: object, vuelo: Path, git_comun: Path) -> str | None:
    """Before: un lanzamiento del vuelo ya trae su puesto.
    During: deja pasar coordinadoras y carpetas reutilizadas; cuenta las demas.
    After: devuelve el motivo para negarlo, o ``None``.
    """
    if puesto in SIN_TOPE:
        return None
    try:
        total = contar(git_comun)
    except OSError as exc:
        return f"tope-carpetas: no se pueden contar ({type(exc).__name__})"
    if total < FRENO or reutiliza(entrada, vuelo):
        return None
    return (
        f"tope-carpetas: hay {total} y el tope es {FRENO}. No se lanza nada nuevo: "
        f"{REMEDIO}; o lanza en una carpeta de una sesion ya cerrada."
    )


def horas_sin_pasada(libro: Path, ahora: dt.datetime) -> float | None:
    """Before: ``libro`` es el JSONL de pasadas y ``ahora`` lleva zona.
    During: busca la ultima pasada aplicada con rc 0; ignora lineas ilegibles.
    After: devuelve las horas transcurridas o ``None`` si no hay ninguna.
    """
    try:
        lineas = libro.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for linea in reversed(lineas):
        try:
            fila = json.loads(linea)
            if fila["aplicado"] is not True or fila["rc"] != 0:
                continue
            ts = dt.datetime.fromisoformat(fila["ts"].replace("Z", "+00:00"))
            return (ahora - ts).total_seconds() / 3600
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def avisos(
    git_comun: Path,
    ahora: dt.datetime,
    libro: Path = PASADAS,
    podas: Path = PODAS,
) -> list:
    """Before: ``ahora`` lleva zona horaria.
    During: compara la cuenta y la ultima pasada buena con sus limites.
    After: devuelve hallazgos ``(clave, nivel, texto)`` para el tick; si no hay
        repositorio donde contar, lanza en vez de callar.
    """
    if not git_comun.is_dir():
        raise FileNotFoundError(git_comun)
    hallazgos = []
    total = contar(git_comun)
    if total >= AVISO:
        nivel = "URGENTE" if total >= FRENO else "AVISO"
        texto = f"Hay {total} carpetas de trabajo (freno en {FRENO}): {REMEDIO}"
        hallazgos.append(("carpetas-tope", nivel, texto))
    if ahora.date().isoformat() >= VIGILA_PASADAS_DESDE:
        horas = horas_sin_pasada(libro, ahora)
        if horas is None or horas > HORAS_AVISO:
            nivel = "URGENTE" if horas is None or horas > HORAS_URGENTE else "AVISO"
            cuanto = "nunca" if horas is None else f"hace {horas:.0f} horas"
            texto = (
                f"La retirada de carpetas no acaba bien ({cuanto} la ultima): "
                "mira la tarea «Retirada worktrees del motor» y su registro en D"
            )
            hallazgos.append(("carpetas-retirada", nivel, texto))
    if ahora.date().isoformat() >= VIGILA_BORRADORES_DESDE:
        horas = horas_sin_pasada(podas, ahora)
        if horas is None or horas > HORAS_BORRADORES:
            cuanto = "nunca" if horas is None else f"hace {horas:.0f} horas"
            texto = (
                f"La poda de borradores no acaba bien ({cuanto} la ultima): "
                "mira la tarea «Poda diaria de borradores» y su registro en D"
            )
            hallazgos.append(("carpetas-borradores", "AVISO", texto))
    if ahora.date().isoformat() >= VIGILA_ARCHIVO_DESDE:
        for clave, nombre, tope, tarea in ARCHIVO:
            horas = horas_sin_pasada(libro.parent.parent / nombre, ahora)
            if horas is None or horas > tope:
                cuanto = "nunca" if horas is None else f"hace {horas:.0f} horas"
                texto = (
                    f"«{tarea}» no acaba bien ({cuanto} la ultima, o no esta el "
                    f"disco): mira la tarea y {nombre} en D"
                )
                hallazgos.append((clave, "AVISO", texto))
    return hallazgos
