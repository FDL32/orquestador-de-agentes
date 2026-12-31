#!/usr/bin/env python3
"""Un solo programa para las tandas: cada entrega escribe solo que se corre.

Uso: ``tanda.py pasos DECL`` (imprime el valor de ``--pasos`` de la cola),
``tanda.py ensaya DECL`` (rc 0/1/2, antes de apuntar, sin correr pruebas con
pytest) y ``tanda.py corre DECL`` (rc 0/1/2/75, solo dentro de la cola).

DECL es un JSON: ``{"arbol": RUTA, "pasos": [PASO, ...]}``. Cada PASO tiene
``nombre`` y ``casos`` (ficheros enteros o casos sueltos con su id real). Ademas:

- verde: ``soltar`` (true: la puerta puede quedarse con los ficheros enteros).
- rojo: ``caen`` (los casos que tienen que caer, todos y solo esos) y ``motivo``
  (expresion que casa con una linea ``E`` del fallo de CADA uno, sin la ``E`` y
  con o sin la clase del error delante). Los demas casos tienen que pasar.
- los dos: ``cambia``, lista de ``[fichero, viejo, nuevo]``; con ``viejo`` nulo se
  pone el fichero como estaba en el commit anterior.

Before: el arbol esta limpio y en el commit que se entrega.
During: pone cada cambio, pide el paso a la cola, juzga lo que la cola dejo
    escrito y devuelve el fichero a su sitio antes del siguiente.
After: el arbol queda como estaba y la salida dice por que no vale cada paso.
    ``recogidas``, ``delegadas`` y ``ejecutadas`` son tres cosas: una delegada no
    se ha ejecutado, y una recogida tampoco.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))

from scripts.flight import cola_pytest as cola  # noqa: E402
from scripts.mutation_cycle import purge_pyc, restore  # noqa: E402


KEYS = {"nombre", "casos", "soltar", "caen", "motivo", "cambia"}
MARKERS = "not integration and not eval"


class DeclaracionError(ValueError):
    """Before: la declaracion o el arbol no valen. During: se propaga a main.
    After: rc 2 con la causa; no se ha corrido ningun paso mas.
    """


def _dice_algo(reason: object) -> bool:
    """Before: reason is what a red step declares. During: try it on nothing.
    After: False if it is not a valid expression or if any failure would fit it.
    """
    try:
        return isinstance(reason, str) and not re.search(reason, "")
    except re.error:
        return False


def _es_cambio(change: object) -> bool:
    """Before: change comes from the JSON. During: look at its three parts.
    After: True for a file and two texts, or for a file and two nulls.
    """
    if not isinstance(change, list) or len(change) != 3:
        return False
    texts = [isinstance(part, str) for part in change]
    return all(texts) or (texts[0] and change[1:] == [None, None])


def lee(path: Path) -> dict[str, Any]:
    """Before: path es el JSON de una entrega. During: comprueba su forma entera.
    After: devuelve la declaracion o lanza DeclaracionError con el paso culpable.
    """
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        steps = [dict(step) for step in value["pasos"]]
        Path(value["arbol"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DeclaracionError(f"declaracion ilegible: {exc!r}") from exc
    names: set[str] = set()
    for step in steps:
        name = step.get("nombre")
        name = name if isinstance(name, str) else ""
        for key in ("casos", "caen", "cambia"):
            items = step.get(key, [])
            if not isinstance(items, list) or (
                key != "cambia" and not all(isinstance(item, str) for item in items)
            ):
                raise DeclaracionError(f"paso {name or '?'}: {key} no es una lista")
        red = "caen" in step or "motivo" in step
        problems = {
            "nombre": not cola.STEP_RE.fullmatch(name) or name in names,
            f"claves {sorted(set(step) - KEYS)}": bool(set(step) - KEYS),
            "casos": not step.get("casos"),
            "caen": red
            and (
                not step.get("caen")
                or not set(step["caen"]) <= set(step.get("casos", []))
            ),
            "motivo": red and not _dice_algo(step.get("motivo")),
            "cambia": not all(map(_es_cambio, step.get("cambia", []))),
            "soltar": bool(step.get("soltar")) and (red or "cambia" in step),
        }
        bad = [what for what, wrong in problems.items() if wrong]
        if bad:
            raise DeclaracionError(f"paso {name or '?'}: no vale {', '.join(bad)}")
        names.add(name)
    if not names:
        raise DeclaracionError("sin pasos")
    return value


def _git(tree: Path, *args: str) -> str:
    """Before: tree es un checkout. During: pregunta a git. After: su salida, o
    DeclaracionError: sin git no se sabe que se esta midiendo.
    """
    result = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=tree,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise DeclaracionError(f"git {args[0]}: rc={result.returncode}")
    return result.stdout.decode("utf-8")


def _limpio(tree: Path) -> None:
    """Before: nada puesto. During: mira el arbol. After: silencio, o error."""
    dirty = _git(tree, "status", "--porcelain")
    if dirty:
        raise DeclaracionError(f"arbol sucio: {dirty.splitlines()[0]}")


def _devuelve(before: dict[Path, bytes]) -> None:
    """Before: before has the bytes of every file touched. During: write them back;
    Windows may hold a file for a moment. After: they are back, or the error rises.
    """
    for left in range(19, -1, -1):
        try:
            restore(before)
            break
        except OSError:
            if not left:
                raise
            time.sleep(0.5)
    purge_pyc(before)


@contextlib.contextmanager
def puesto(tree: Path, changes: list[list[str | None]]) -> Iterator[None]:
    """Before: tree esta limpio. During: aplica changes; cada ``viejo`` tiene que
    estar una sola vez y el resultado tiene que ser Python valido.
    After: los ficheros vuelven byte a byte, tambien si algo falla en medio.
    """
    before: dict[Path, bytes] = {}
    try:
        for relative, old, new in changes:
            path = tree / str(relative)
            data = path.read_bytes()
            text = data.decode("utf-8")
            if "\r\n" in text and old is not None:  # the JSON is written with \n
                old, new = (str(t).replace("\n", "\r\n") for t in (old, new))
            if old is None:
                text = _git(tree, "show", f"HEAD~1:{relative}")
            elif text.count(old) != 1:
                raise DeclaracionError(
                    f"{relative}: el texto viejo sale {text.count(old)} veces: {old[:60]!r}"
                )
            else:
                text = text.replace(old, str(new))
            if path.suffix == ".py":
                ast.parse(text)
            before.setdefault(path, data)
            path.write_bytes(text.encode("utf-8"))
        purge_pyc(before)
        yield
    except (OSError, SyntaxError) as exc:
        raise DeclaracionError(f"no se puede poner el cambio: {exc!r}") from exc
    finally:
        _devuelve(before)


def _fallos(output: str) -> dict[str, list[str]]:
    """Before: output has the failures as pytest prints them. During: split it by
    the header of each one; what a test captured is not its failure.
    After: return ``{header: its E lines}``. The ">" line is left out: it is the
    source of the test, and always has its text.
    """
    blocks: dict[str, list[str]] = {}
    lines: list[str] = []
    for line in output.splitlines():
        header = re.fullmatch(r"_+ (?:ERROR at \w+ of )?([^\W_].*) _+", line.rstrip())
        error = re.match(r"\s*E\s+(.*)", line)
        if header:
            lines = blocks.setdefault(header[1], [])
        elif re.match(r"-+ Captured ", line):
            lines = []
        elif error:
            lines.append(error[1])
    return blocks


def _cabecera(case: str) -> str:
    """Before: case is a node id. During: drop its file. After: pytest's header."""
    plain, bracket, suffix = case.partition("::")[2].partition("[")
    return plain.replace("::", ".") + bracket + suffix


def juzga(step: dict[str, Any], counted: dict[str, Any], output: str) -> str | None:
    """Before: counted es lo que la cola guardo del paso; output, su salida.
    During: cae exactamente lo declarado (en un verde, nada), cada caida tiene una
        linea ``E`` suya que casa con el motivo, y lo demas que se pidio esta
        delegado o paso.
    After: devuelve None si vale, o por que no.
    """
    results: dict[str, str] = counted["pruebas"]
    fell = {case for case, state in results.items() if state in {"failed", "error"}}
    expected = set(step.get("caen", []))
    blocks = _fallos(output)
    every = [line[:120] for lines in blocks.values() for line in lines]
    seen = " | ".join(every[:3]) or "sin lineas de fallo"
    if not expected and fell:
        return f"caen {sorted(fell)}: {seen}"
    if fell != expected:
        extra, lost = sorted(fell - expected), sorted(expected - fell)
        return f"no caen las declaradas: sobran {extra}, faltan {lost}"
    for case in step["casos"]:
        if case in expected or case in counted["delegadas"]:
            continue
        own = {
            state
            for name, state in results.items()
            if name == case or name.startswith((f"{case}::", f"{case}["))
        }
        if "passed" not in own or ("::" in case and own != {"passed"}):
            return f"{case}: ni delegada ni aprobada ({sorted(own) or 'sin resultado'})"
    for case in sorted(expected):
        lines = blocks.get(_cabecera(case), [])
        # With and without its class: "AssertionError: assert 0 == 1".
        texts = [*lines, *(re.sub(r"^[\w.]+: ", "", line) for line in lines)]
        if not any(re.search(step["motivo"], text) for text in texts):
            why = " | ".join(line[:120] for line in lines[:3]) or "sin lineas de fallo"
            return f"cae por otro motivo {case}: {why}"
    return None


def corre(value: dict[str, Any]) -> int:
    """Before: la cola lanzo este programa y la entrada esta en tanda.
    During: pide cada paso a ``cola_pytest.py paso`` y juzga lo que guardo.
    After: 0 si valen todos; 1 y sus causas; el rc de la cola si ella para.
    """
    tree = Path(value["arbol"])
    flight = Path(os.environ["COLA_PYTEST_FLIGHT_DIR"])
    entry_id = os.environ["COLA_PYTEST_ENTRADA"]
    _limpio(tree)
    bad: list[str] = []
    for step in value["pasos"]:
        order = [sys.executable, os.environ["COLA_PYTEST_PROGRAMA"], "paso"]
        order += ["--entrada", entry_id, "--nombre", step["nombre"]]
        order += ["--soltar"] if step.get("soltar") else []
        with puesto(tree, step.get("cambia", [])):
            rc = subprocess.run(  # noqa: S603
                [*order, "--", *step["casos"]], cwd=tree, check=False
            ).returncode
        if rc not in {0, 1}:
            return rc
        entry = cola._load_entry(flight, entry_id) or {}
        counted = entry.get("pasos", {}).get(step["nombre"], {}).get("cuentas")
        if not counted:
            raise DeclaracionError(f"{step['nombre']}: la cola no guardo su cuenta")
        folder = cola._queue_dir(flight) / "salidas"
        prefix = f"{entry_id}-paso-{step['nombre']}-"
        attempt = entry["pasos"][step["nombre"]]["intentos"]
        output = folder / f"{prefix}{attempt}-stdout.txt"
        text = output.read_text(encoding="utf-8", errors="replace") if attempt else ""
        problem = juzga(step, counted, text)
        # 0 is the declared color, also for a red step: the runner broke by itself.
        if rc and not problem:
            problem = f"la cola da el paso por malo: codigo {entry['pasos'][step['nombre']]['rc']}"
        verdict = f"NO VALE: {problem}" if problem else "vale"
        print(
            cola._ascii(
                f"{step['nombre']}: recogidas=- delegadas={len(counted['delegadas'])}"
                f" ejecutadas={len(counted['pruebas'])} {verdict}"
            ),
            flush=True,
        )
        if problem and "caen" not in step:
            return 1  # sin los verdes, los rojos no dicen nada
        bad += [step["nombre"]] if problem else []
    _limpio(tree)
    print(f"FIN no valen: {', '.join(bad) or 'ninguno'}")
    return int(bool(bad))


# The child of the runner OF THE TREE: a change may break the environment it gives.
_COLLECT = """
import sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from scripts import run_pytest_safe as runner
with tempfile.TemporaryDirectory() as folder:
    log = Path(folder) / "log.txt"
    raise SystemExit(runner.stream_pytest(sys.argv[1:], log_path=log)[0])
"""


def _recoge(tree: Path, cases: list[str]) -> tuple[list[str], str]:
    """Before: tree tiene puesto el cambio del paso. During: el corredor de ESE arbol
    lanza un pytest que recoge y no ejecuta, sin turno ni sello.
    After: devuelve los ids y ''; o [] y la causa.
    """
    pytest_order = [sys.executable, "-m", "pytest", "--collect-only", "-q"]
    pytest_order += ["--no-header", "-p", "no:cacheprovider", "-m", MARKERS, *cases]
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-B", "-c", _COLLECT, *pytest_order],
        cwd=tree,
        env=cola._clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    ids = [x.strip() for x in result.stdout.splitlines() if re.match(r"\S.*\.py::", x)]
    if result.returncode != 0 or not ids:
        lines = [x for x in (result.stdout + result.stderr).splitlines() if x.strip()]
        why = [x for x in lines if re.search("ERROR|Error", x)][:3] or lines[-3:]
        return [], f"no se recoge, rc={result.returncode}: {' | '.join(why)}"
    return ids, ""


def _llama(tree: Path, cases: list[str]) -> tuple[dict[str, str], str]:
    """Before: cases son sueltos. During: los llama sin pytest dentro de tree.
    After: devuelve ``{caso: estado}`` y las lineas de sus fallos.
    """
    program = MOTOR_ROOT / "scripts" / "flight" / "llama_pruebas.py"
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-B", str(program), "--raiz", str(tree), *cases],
        cwd=tree,
        env=cola._clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    try:
        answer = json.loads(result.stdout.splitlines()[-1])
    except (IndexError, ValueError) as exc:
        raise DeclaracionError(f"no se llaman: {result.stderr[-200:]}") from exc
    return (
        {case: state for case, (state, _why) in answer.items()},
        "\n".join(
            f"____ {_cabecera(case)} ____\n{why}"
            for case, (_state, why) in answer.items()
        ),
    )


def ensaya(value: dict[str, Any]) -> int:
    """Before: el arbol esta limpio y la tanda sin apuntar.
    During: por paso, pone el cambio, recoge de verdad y llama a los casos
        sueltos con sus carpetas dentro del arbol. Un fichero entero solo se recoge.
    After: 0 si nada impide apuntarla. No es la tanda: ninguna prueba ha corrido
        con pytest, y lo que se delega lo decide la cola.
    """
    tree = Path(value["arbol"])
    _limpio(tree)
    bad = 0
    for step in value["pasos"]:
        with puesto(tree, step.get("cambia", [])):
            ids, problem = _recoge(tree, step["casos"])
            loose = [case for case in step["casos"] if "::" in case]
            whole = [case for case in step["casos"] if "::" not in case]
            states, text = _llama(tree, loose) if loose and not problem else ({}, "")
        counted = {"pruebas": states, "delegadas": whole}
        if not problem:
            problem = juzga(step, counted, text) or ""
        line = (
            f"{step['nombre']}: recogidas={len(ids) or '-'} llamadas={len(states)}"
            f" sin_llamar={','.join(whole) or '-'} {'NO VALE: ' + problem if problem else 'vale'}"
        )
        print(cola._ascii(line), flush=True)
        bad += bool(problem)
    _limpio(tree)
    print(f"ENSAYO pasos={len(value['pasos'])} no_valen={bad}")
    return int(bool(bad))


def main(argv: list[str] | None = None) -> int:
    """Before: argv trae una orden y una declaracion. During: la cumple.
    After: rc de la orden; 2 con la causa si la declaracion o el arbol no valen.
    """
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("orden", choices=("pasos", "ensaya", "corre"))
    parser.add_argument("declaracion", type=Path)
    args = parser.parse_args(argv)
    try:
        value = lee(args.declaracion)
        if args.orden == "pasos":
            colors = {True: "rojo", False: "verde"}
            print(
                ",".join(f"{s['nombre']}={colors['caen' in s]}" for s in value["pasos"])
            )
            return 0
        return corre(value) if args.orden == "corre" else ensaya(value)
    except DeclaracionError as exc:
        print(cola._ascii(f"NO VALE {exc}"), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
