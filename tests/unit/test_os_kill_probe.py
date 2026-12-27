"""Censo de llamadas a ``os.kill(..., 0)`` sin guarda de plataforma."""

import ast
import os
import subprocess
import textwrap
from pathlib import Path


# La guarda de esta funcion esta en quien la llama, no dentro de ella.
EXCEPCIONES = frozenset({("scripts/prune_runtime_retention.py", "_pid_is_alive")})


def _mira_plataforma(node: ast.AST) -> bool:
    """Detecta la guarda de plataforma en un nodo AST.

    Before: ``node`` es una funcion AST que puede consultar la plataforma.
    During: recorre atributos ``os.name`` y ``sys.platform``.
    After: devuelve ``True`` si la funcion contiene alguna de esas consultas.
    """
    return any(
        isinstance(child, ast.Attribute)
        and (
            (
                isinstance(child.value, ast.Name)
                and child.value.id == "os"
                and child.attr == "name"
            )
            or (
                isinstance(child.value, ast.Name)
                and child.value.id == "sys"
                and child.attr == "platform"
            )
        )
        for child in ast.walk(node)
    )


def _git_python_files(root: Path) -> list[str]:
    """Obtiene los Python versionados que contienen la sonda.

    Before: ``root`` es la raiz de un repositorio Git.
    During: ejecuta ``git grep`` sin heredar variables ``GIT_*``.
    After: devuelve rutas relativas o falla si Git falla o no hay resultados.
    """
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "grep",
            "-l",
            "-z",
            "-F",
            "-e",
            "os.kill(",
            "--",
            "*.py",
        ],
        capture_output=True,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("git grep fallo")
    names = [name for name in result.stdout.decode().split("\0") if name]
    if not names:
        raise RuntimeError("no hay ficheros Python con os.kill")
    return names


def unguarded_probes(root: Path) -> list[tuple[str, str]]:
    """Censa cada llamada a ``os.kill(..., 0)`` sin guarda de plataforma.

    Before: ``root`` contiene el repositorio que se quiere auditar.
    During: parsea cada Python versionado y registra funcion o ``-`` de modulo.
    After: devuelve rutas y nombres sin incluir la excepcion declarada.
    """
    root = Path(root)
    findings = []
    for relative in _git_python_files(root):
        route = relative.replace("\\", "/")
        tree = ast.parse((root / relative).read_text(encoding="utf-8-sig"))

        class Visitor(ast.NodeVisitor):
            def __init__(self, route):
                self.route = route
                self.functions = []

            def visit_FunctionDef(self, node):
                self.functions.append(node)
                self.generic_visit(node)
                self.functions.pop()

            def visit_AsyncFunctionDef(self, node):
                self.visit_FunctionDef(node)

            def visit_Call(self, node):
                if (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                    and node.func.attr == "kill"
                    and len(node.args) == 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == 0
                ):
                    function = self.functions[-1] if self.functions else None
                    name = function.name if function else "-"
                    if function is not None and _mira_plataforma(function):
                        return
                    if (self.route, name) not in EXCEPCIONES:
                        findings.append((self.route, name))
                self.generic_visit(node)

        Visitor(route).visit(tree)
    return findings


def test_248p_p07_el_repositorio_no_tiene_sondas_sin_guarda() -> None:
    """p-07: el censo del repositorio no deja sondas sin guarda.

    Before: el repositorio activo contiene las llamadas versionadas.
    During: se ejecuta el censo sobre su raiz real.
    After: el resultado es la lista vacia.
    """
    root = Path(__file__).resolve().parents[2]
    assert unguarded_probes(root) == []


def test_248p_p07_el_censo_nombra_la_llamada_sin_guarda(tmp_path) -> None:
    """p-07: el censo nombra funcion, modulo y excepcion por ruta.

    Before: un juguete Git contiene sondas guardadas, sin guardar y exceptuadas.
    During: se versionan los ficheros y se ejecuta el censo.
    After: solo aparecen las tres llamadas sin guarda esperadas.
    """
    (tmp_path / "one.py").write_text(
        textwrap.dedent(
            """
            import os
            import sys

            def plain(pid):
                os.kill(pid, 0)

            def guarded(pid):
                if os.name == "nt":
                    os.kill(pid, 0)

            def platform(pid):
                if sys.platform.startswith("win"):
                    os.kill(pid, 0)

            def fuerza(pid):
                os.kill(pid, 9)

            os.kill(9, 0)

            def _pid_is_alive(pid):
                os.kill(pid, 0)
            """
        ).lstrip(),
        encoding="utf-8",
    )
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "prune_runtime_retention.py").write_text(
        textwrap.dedent(
            """
            import os

            def _pid_is_alive(pid):
                os.kill(pid, 0)
            """
        ).lstrip(),
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "init"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True
    )
    assert unguarded_probes(tmp_path) == [
        ("one.py", "plain"),
        ("one.py", "-"),
        ("one.py", "_pid_is_alive"),
    ]
