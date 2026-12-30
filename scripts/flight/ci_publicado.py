#!/usr/bin/env python3
"""Mira en GitHub si las comprobaciones de lo publicado han salido bien.

Before: el motor y el destino tienen ``refs/remotes/origin/main``, que git mueve al
    publicar, y ``gh`` puede leer los dos repositorios.
During: pide el run de ``Quality Gates`` de ese commit exacto, sin escribir en GitHub,
    y lee el registro una sola vez, cuando sale verde, para contar los fallos de los
    pasos que no bloquean.
After: devuelve una linea por publicacion y guarda lo visto en ``ci_publicado.json``,
    en la carpeta del vuelo. Solo un run terminado en ``success`` sale VERDE.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


FLUJO = "Quality Gates"
RAMA = "main"
REF = f"refs/remotes/origin/{RAMA}"
ESTADO = "ci_publicado.json"
TOPE_S = 30
SIN_RESULTADO_H = 6
SUELTA_H = 24
LECTURAS_REGISTRO = 3
_CAMPOS = "databaseId,attempt,status,conclusion,headSha,headBranch,workflowName"
_REMOTO = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
_RECUENTO = re.compile(r"\b\d+ (?:passed|failed|errors?)\b.* in [\d.]+s\b")
_FALLOS = re.compile(r"\b(\d+) (?:failed|errors?)\b")

Corre = Callable[[list[str]], tuple[int | None, str]]


def corre_orden(orden: list[str]) -> tuple[int | None, str]:
    """Ejecuta una lectura de git o gh con tope de tiempo.

    Before: ``orden`` no pasa por un shell y no escribe en ningun repositorio.
    During: captura la salida; un ejecutable ausente o un tope agotado no lanzan.
    After: devuelve ``(rc, texto)``; el texto es stdout, o el motivo si fallo.
    """
    try:
        hecho = subprocess.run(  # noqa: S603
            orden,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TOPE_S,
            check=False,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, type(exc).__name__
    if hecho.returncode:
        motivo = hecho.stderr.strip().splitlines()
        return hecho.returncode, motivo[0][:160] if motivo else "sin motivo"
    return 0, hecho.stdout


def publicado(raiz: Path, corre: Corre) -> tuple[str, str]:
    """Lee que commit se publico y en que repositorio de GitHub.

    Before: ``raiz`` esta dentro de un repositorio con remoto ``origin``.
    During: lee la referencia remota local, sin fetch, y la direccion del remoto.
    After: devuelve ``(repositorio, sha40)`` o lanza ``ValueError`` sin la direccion.
    """
    rc, sha = corre(["git", "-C", str(raiz), "rev-parse", "--verify", REF])
    sha = sha.strip()
    if rc != 0 or re.fullmatch(r"[0-9a-f]{40}", sha) is None:
        raise ValueError(f"no se lee {REF}")
    rc, direccion = corre(["git", "-C", str(raiz), "remote", "get-url", "origin"])
    hallado = _REMOTO.search(direccion.strip())
    if rc != 0 or hallado is None:
        raise ValueError("origin no es un repositorio de GitHub")
    return hallado[1], sha


def mira_run(repo: str, sha: str, corre: Corre) -> dict[str, Any] | None:
    """Pide el ultimo run de ese commit en main.

    Before: ``repo`` y ``sha`` proceden de ``publicado``.
    During: consulta ``gh run list`` y vuelve a comprobar aqui cada filtro.
    After: devuelve el run, ``None`` si no hay ninguno, o lanza ``ValueError``.
    """
    orden = ["gh", "run", "list", "-R", repo, "--workflow", FLUJO, "--branch", RAMA]
    rc, texto = corre([*orden, "--commit", sha, "--json", _CAMPOS])
    if rc != 0:
        raise ValueError(f"gh no contesta: {texto}")
    try:
        runs = [
            run
            for run in json.loads(texto)
            if (run["headSha"], run["headBranch"], run["workflowName"])
            == (sha, RAMA, FLUJO)
        ]
        return max(
            runs, key=lambda run: (run["databaseId"], run["attempt"]), default=None
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"respuesta de gh ilegible: {type(exc).__name__}") from exc


def fallos_aparte(registro: str) -> str:
    """Cuenta los fallos de los dos pasos que no bloquean.

    Before: ``registro`` es la salida de ``gh run view --log`` de un run del motor.
    During: parte cada job por sus ordenes y reconoce los pasos por su orden, no por
        su posicion; toma el ultimo recuento de pytest de cada uno.
    After: devuelve ``paralelo 5+5, eval 3+3``, un numero por job; lanza
        ``ValueError`` si falta un paso o su recuento.
    """
    pasos: dict[str, list[list[str]]] = {}
    for linea in registro.splitlines():
        job, _, resto = linea.partition("\t")
        texto = resto.rpartition("\t")[2].partition(" ")[2]
        tramos = pasos.setdefault(job, [[]])
        if texto.startswith("##[group]Run "):
            tramos.append([])
        tramos[-1].append(texto)
    cuentas: dict[str, list[int]] = {"paralelo": [], "eval": []}
    for tramos in pasos.values():
        for tramo in tramos:
            cuerpo = "\n".join(tramo)
            if "run_pytest_safe.py" not in cuerpo:
                continue
            if "--xdist-workers" in tramo[0]:
                nombre = "paralelo"
            elif "-- -m eval" in cuerpo:
                nombre = "eval"
            else:
                continue
            recuentos = [texto for texto in tramo if _RECUENTO.search(texto)]
            if recuentos:
                cuentas[nombre].append(
                    sum(int(numero) for numero in _FALLOS.findall(recuentos[-1]))
                )
    if any(len(valores) != len(pasos) for valores in cuentas.values()):
        raise ValueError("faltan pasos o recuentos en el registro")
    return ", ".join(
        f"{nombre} {'+'.join(map(str, valores))}" for nombre, valores in cuentas.items()
    )


def pasos_del_rojo(texto: str) -> str:
    """Dice, por cada job que no acabo bien, que paso cayo y como acabaron los que bloquean.

    Before: ``texto`` es el JSON de ``gh run view --json jobs`` de un run en rojo.
    During: aparta los pasos de limpieza y los que llevan ``non-blocking`` en el nombre;
        los demas bloquean. GitHub da por bueno un paso con ``continue-on-error``
        aunque se corte: si todos los que bloquean acabaron bien, lo dice y nombra el
        ultimo paso que llego a correr, sin llamarlo culpable.
    After: devuelve una frase por job; lanza ``ValueError`` si falta algo.
    """
    try:
        frases = []
        for job in json.loads(texto)["jobs"]:
            if job["conclusion"] == "success":
                continue
            pasos = [
                (paso["name"], paso["conclusion"])
                for paso in job["steps"]
                if not paso["name"].startswith(("Post ", "Complete job"))
            ]
            bloquean = [paso for paso in pasos if "non-blocking" not in paso[0]]
            if not bloquean:
                raise ValueError("job sin pasos")
            malos = [paso for paso in bloquean if paso[1] != "success"]
            if malos:
                # Un paso saltado antes del que cayo no lo tapa.
                nombre, final = min(malos, key=lambda paso: paso[1] == "skipped")
                verbo = "no corrio" if final == "skipped" else "cayo"
                frase = f"{verbo} '{nombre}' ({final or 'sin resultado'})"
            else:
                ultimo = [nombre for nombre, final in pasos if final != "skipped"][-1]
                frase = (
                    f"los {len(bloquean)} pasos que bloquean acabaron bien; "
                    f"el ultimo que corrio, '{ultimo}'"
                )
            frases.append(f"{job['name']}: {frase}")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("pasos ilegibles") from exc
    if not frases:
        raise ValueError("ningun job en rojo")
    return "; ".join(frases)


def _lee_estado(ruta: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Lee lo que dejo escrito el tick anterior, sea de quien sea.

    Before: ``ruta`` puede no existir.
    During: exige la forma ``repositorio -> sha -> ficha`` con su hora de primera vista.
    After: devuelve las fichas; lanza ``ValueError`` u ``OSError`` si no se lee.
    """
    if not ruta.exists():
        return {"motor": {}, "destino": {}}
    datos = json.loads(ruta.read_text(encoding="utf-8"))
    try:
        fichas = {nombre: dict(datos[nombre]) for nombre in ("motor", "destino")}
        for vistos in fichas.values():
            for ficha in vistos.values():
                float(ficha["visto"])
                str(ficha["repo"])
    except (KeyError, TypeError) as exc:
        raise ValueError("forma desconocida") from exc
    return fichas


def _guarda_estado(ruta: Path, fichas: dict[str, Any]) -> None:
    """Reemplaza de una vez el fichero de estado.

    Before: ``ruta`` esta en la carpeta del vuelo.
    During: escribe un temporal al lado y lo renombra encima.
    After: el fichero esta entero, el viejo o el nuevo, y no quedan temporales.
    """
    fd, temporal = tempfile.mkstemp(prefix=f".{ruta.name}.", dir=ruta.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as salida:
            json.dump(fichas, salida, ensure_ascii=False, indent=1, sort_keys=True)
            salida.write("\n")
        os.replace(temporal, ruta)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporal)


def _apunta_pasos(ficha: dict[str, Any], repo: str, corre: Corre) -> str:
    """Pide los pasos de un run en rojo, una vez por intento.

    Before: ``ficha`` tiene ``run`` e ``intento`` y su color es ROJO.
    During: consulta ese intento exacto y guarda la frase en la ficha.
    After: devuelve la frase, o ``pasos NO MEDIDOS`` si no se pudo leer; en ese
        caso el tick siguiente lo vuelve a pedir. Nunca cambia el color.
    """
    cual = [ficha["run"], ficha["intento"]]
    if ficha.get("pasos_de") != cual:
        orden = ["gh", "run", "view", str(ficha["run"]), "-R", repo]
        rc, texto = corre(
            [*orden, "--attempt", str(ficha["intento"]), "--json", "jobs"]
        )
        try:
            if rc != 0:
                raise ValueError(texto)
            ficha.update(pasos=pasos_del_rojo(texto), pasos_de=cual)
        except ValueError:
            return "pasos NO MEDIDOS"
    return ficha["pasos"]


def _mira_ficha(
    nombre: str, sha: str, ficha: dict[str, Any], ahora: float, corre: Corre
) -> tuple[str, int, bool]:
    """Actualiza una publicacion y escribe su linea.

    Before: ``ficha`` trae repositorio y hora de primera vista; puede traer un color.
    During: un VERDE no se vuelve a pedir; un ROJO si, porque se puede repetir.
    After: devuelve ``(linea, rc, terminada)`` y deja la ficha al dia.
    """
    corto, repo = sha[:12], ficha["repo"]
    if ficha.get("color") != "VERDE":
        try:
            run = mira_run(repo, sha, corre)
            motivo = "GitHub aun no tiene run"
        except ValueError as exc:
            run, motivo = None, str(exc)
        if run is not None:
            ficha.update(run=run["databaseId"], intento=run["attempt"])
            if run["status"] == "completed" and run["conclusion"]:
                ficha["color"] = "VERDE" if run["conclusion"] == "success" else "ROJO"
                ficha["conclusion"] = run["conclusion"]
            else:
                ficha.pop("color", None)
                motivo = f"run {run['databaseId']} en curso ({run['status']})"
        if "color" not in ficha:
            horas = (ahora - float(ficha["visto"])) / 3600
            if horas >= SIN_RESULTADO_H:
                return (
                    f"AVISO ci-sin-resultado {nombre} {corto}: {horas:.0f} h sin "
                    f"resultado; {motivo}",
                    1,
                    horas >= SUELTA_H,
                )
            return f"PENDIENTE ci {nombre} {corto}: {motivo}", 1, False
    cual = f"run {ficha['run']} intento {ficha['intento']}"
    if ficha["color"] == "ROJO":
        return (
            f"AVISO ci-rojo {nombre} {corto}: {ficha['conclusion']}, {cual}; "
            f"{_apunta_pasos(ficha, repo, corre)}; "
            f"gh run view {ficha['run']} -R {repo} --log-failed",
            1,
            True,
        )
    if (
        nombre == "motor"
        and "aparte" not in ficha
        and ficha.get("lecturas", 0) < LECTURAS_REGISTRO
    ):
        ficha["lecturas"] = ficha.get("lecturas", 0) + 1
        rc, registro = corre(
            ["gh", "run", "view", str(ficha["run"]), "-R", repo, "--log"]
        )
        with contextlib.suppress(ValueError):
            if rc == 0:
                ficha["aparte"] = fallos_aparte(registro)
    aparte = (
        f"; fallos que no bloquean: {ficha.get('aparte', 'NO MEDIDO')}"
        if nombre == "motor"
        else ""
    )
    return f"CI {nombre} {corto}: VERDE, {cual}{aparte}", 0, True


def revisa(
    rol: str,
    flight_dir: Path,
    motor_root: Path,
    ahora: float | None = None,
    corre: Corre = corre_orden,
) -> tuple[list[str], int]:
    """Mira las publicaciones sin resultado y la ultima de cada repositorio.

    Before: ``flight_dir`` esta dentro del destino y ``motor_root`` es el motor.
    During: solo trabaja para la coordinadora. Apunta la publicacion nueva antes de
        preguntar por ella y no suelta la anterior hasta que tiene resultado o
        lleva un dia avisando. Si no se sabe que se publico, calla lo VERDE.
    After: devuelve ``(lineas, rc)``: 0 si todo esta VERDE, 1 si algo esta ROJO,
        pendiente o sin medir.
    """
    if rol != "coordinadora":
        return [], 0
    ahora = time.time() if ahora is None else ahora
    ruta = Path(flight_dir) / ESTADO
    lineas: list[str] = []
    peor = 0
    try:
        fichas = _lee_estado(ruta)
    except (OSError, ValueError) as exc:
        return [f"NO_MEDIDO ci estado ilegible ({exc}); aparta {ruta}"], 1
    for nombre, raiz in (("motor", motor_root), ("destino", flight_dir)):
        vistos = fichas[nombre]
        ultimo = None
        try:
            repo, ultimo = publicado(Path(raiz), corre)
            vistos.setdefault(ultimo, {"repo": repo, "visto": ahora})
        except ValueError as exc:
            lineas.append(f"NO_MEDIDO ci {nombre}: {exc}")
            peor = 1
        for sha in list(vistos):
            linea, rc, terminada = _mira_ficha(nombre, sha, vistos[sha], ahora, corre)
            if rc or ultimo is not None:
                lineas.append(linea)
            peor = max(peor, rc)
            if terminada and ultimo not in (None, sha):
                del vistos[sha]
    try:
        _guarda_estado(ruta, fichas)
    except OSError as exc:
        lineas.append(f"NO_MEDIDO ci no se pudo guardar {ruta}: {exc}")
        peor = 1
    return lineas, peor


def main(argv: list[str] | None = None) -> int:
    """Hace una mirada a mano, igual que la del tick.

    Before: ``argv`` da la carpeta del vuelo y, si no es la propia, la del motor.
    During: llama a ``revisa`` como coordinadora.
    After: imprime sus lineas y devuelve su rc.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flight-dir", type=Path, required=True)
    parser.add_argument(
        "--motor-root", type=Path, default=Path(__file__).resolve().parents[2]
    )
    args = parser.parse_args(argv)
    lineas, rc = revisa("coordinadora", args.flight_dir, args.motor_root)
    print("\n".join(lineas))
    return rc


if __name__ == "__main__":
    sys.exit(main())
