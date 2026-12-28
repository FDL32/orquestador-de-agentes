"""Proyecto de OpenCode aislado y ya sembrado, para las pruebas `eval` (WOT-2026-251i).

OpenCode instala su paquete de plugins (unos 3.700 ficheros, desde la red) en
cada carpeta `.opencode` que no lo tiene, y sube por los directorios buscando
otras. Las pruebas miran agentes y permisos, no plugins: sin este modulo, su
resultado dependia de cuanto tardase esa descarga.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from functools import cache
from pathlib import Path


PAQUETE = "@opencode-ai/plugin"
_INSTALADO = shutil.ignore_patterns(
    "node_modules", "package.json", "package-lock.json", "bun.lock"
)


@cache
def version_opencode(ejecutable: str) -> str:
    """Before: `ejecutable` es el binario real de OpenCode.

    During: le pide su version una sola vez por proceso.
    After: devuelve el texto de la version; si el binario falla, lanza.
    """
    salida = subprocess.run(
        [ejecutable, "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return salida.stdout.strip()


def _declara_instalado(carpeta: Path, version: str) -> None:
    """Before: `carpeta` es un `.opencode`, exista o no, sin `node_modules`.

    During: crea `node_modules` vacio y los dos ficheros de npm.
    After: OpenCode da por instalado en ella su paquete de plugins.
    """
    (carpeta / "node_modules").mkdir(parents=True)
    dependencias = {"dependencies": {PAQUETE: version}}
    (carpeta / "package.json").write_text(json.dumps(dependencias), encoding="utf-8")
    (carpeta / "package-lock.json").write_text(
        json.dumps(
            {
                "name": ".opencode",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {"": dependencias},
            }
        ),
        encoding="utf-8",
    )


def proyecto_opencode(
    raiz: Path, version: str, origen: Path | None = None, hija: str = ""
) -> Path:
    """Before: `raiz` es una carpeta de prueba, con o sin `.opencode`.

    During: copia el `.opencode` de `origen`, si se da, sin lo instalado; crea
        un repositorio vacio, que corta la busqueda hacia arriba; y declara el
        paquete de plugins como ya instalado en `version`. Con `hija`, lo
        declara tambien en esa subcarpeta, que no lleva repositorio propio:
        desde ella OpenCode sube y mezcla los agentes de las dos.
    After: devuelve `raiz`. OpenCode lee en ella los mismos agentes y permisos
        sin descargar nada.
    """
    if origen is not None:
        shutil.copytree(
            origen / ".opencode",
            raiz / ".opencode",
            ignore=_INSTALADO,
            dirs_exist_ok=True,
        )
    for proyecto in {raiz, raiz / hija}:
        _declara_instalado(proyecto / ".opencode", version)
    subprocess.run(["git", "init", "-q", str(raiz)], check=True)
    return raiz


def exige_sin_instalar(raiz: Path) -> None:
    """Before: OpenCode ya ha corrido en `raiz`, creada por `proyecto_opencode`.

    During: busca ficheros en el `node_modules` de cada `.opencode` que haya
        en `raiz`, tambien en el de la carpeta hija.
    After: lanza AssertionError si OpenCode ha instalado algo: la siembra ha
        dejado de valer y la prueba vuelve a depender de la red.
    """
    instalados = [
        p
        for carpeta in raiz.rglob(".opencode")
        for p in (carpeta / "node_modules").rglob("*")
        if p.is_file()
    ]
    assert not instalados, (
        f"i-02: OpenCode ha instalado {len(instalados)} ficheros en {raiz}: "
        "la siembra de tests/_opencode_aislado.py ya no vale para esta version"
    )
