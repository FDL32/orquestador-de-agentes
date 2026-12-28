"""WOT-2026-251i: la siembra que evita que OpenCode descargue paquetes en las pruebas."""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests._opencode_aislado import (
    PAQUETE,
    exige_sin_instalar,
    proyecto_opencode,
    version_opencode,
)
from tests.unit import (
    test_check_agent_write_enforced as escritura,
    test_ensemble_dispatch as despacho,
)


def test_251i_siembra_y_copia_sin_lo_instalado(tmp_path: Path) -> None:
    """i-01: agentes copiados, plugin declarado en la version dada y raiz propia."""
    origen = tmp_path / "origen"
    (origen / ".opencode/agents").mkdir(parents=True)
    (origen / ".opencode/agents/auditor.md").write_text("texto", encoding="utf-8")
    (origen / ".opencode/node_modules/x").mkdir(parents=True)
    (origen / ".opencode/node_modules/x/i.js").write_text("1", encoding="utf-8")
    (origen / ".opencode/package.json").write_text("{}", encoding="utf-8")
    raiz = tmp_path / "raiz"
    raiz.mkdir()

    assert proyecto_opencode(raiz, "9.9.9", origen, "hija") == raiz, (
        "i-01: devuelve raiz"
    )

    carpeta = raiz / ".opencode"
    assert (carpeta / "agents/auditor.md").read_text(encoding="utf-8") == "texto", (
        "i-01: el agente se copia tal cual"
    )
    assert list((carpeta / "node_modules").iterdir()) == [], (
        "i-01: lo instalado en el origen no se copia"
    )
    declarado = json.loads((carpeta / "package.json").read_text(encoding="utf-8"))
    cerrojo = json.loads((carpeta / "package-lock.json").read_text(encoding="utf-8"))
    assert declarado["dependencies"] == {PAQUETE: "9.9.9"}, "i-01: package.json"
    assert cerrojo["packages"][""]["dependencies"] == {PAQUETE: "9.9.9"}, (
        "i-01: package-lock.json"
    )
    assert (raiz / ".git").is_dir(), "i-01: sin .git OpenCode sube al repositorio"
    hija = raiz / "hija"
    assert sorted(p.name for p in hija.rglob("*")) == [
        ".opencode",
        "node_modules",
        "package-lock.json",
        "package.json",
    ], "i-01: la hija se declara instalada, sin repositorio propio"


def test_251i_avisa_si_opencode_instala(tmp_path: Path) -> None:
    """i-02: carpetas vacias pasan; un solo fichero instalado tumba la prueba."""
    proyecto_opencode(tmp_path, "9.9.9")
    paquete = tmp_path / ".opencode/node_modules/zod"
    paquete.mkdir()
    exige_sin_instalar(tmp_path)
    (paquete / "index.js").write_text("1", encoding="utf-8")
    with pytest.raises(AssertionError, match="i-02: OpenCode ha instalado 1 ficheros"):
        exige_sin_instalar(tmp_path)
    en_la_hija = tmp_path / "hija/.opencode/node_modules"
    en_la_hija.mkdir(parents=True)
    (en_la_hija / "index.js").write_text("1", encoding="utf-8")
    with pytest.raises(AssertionError, match="i-02: OpenCode ha instalado 2 ficheros"):
        exige_sin_instalar(tmp_path)


def test_251i_la_version_sale_del_binario(tmp_path: Path) -> None:
    """i-03: se pregunta al ejecutable; si no contesta, no se inventa ninguna."""
    esperada = "Python " + sys.version.split()[0]
    assert version_opencode(sys.executable) == esperada, "i-03: version del binario"
    with pytest.raises(FileNotFoundError):
        version_opencode(str(tmp_path / "no-existe"))


class _SembradoError(Exception):
    """La prueba ha llegado a la siembra."""


class _ComprobadoError(Exception):
    """La prueba ha llegado a comprobar que no se instalo nada."""


_LAS_SIETE = pytest.mark.parametrize(
    ("modulo", "nombre", "hija"),
    [
        (escritura, "test_destino_artifact_parses_and_renders_via_opencode", ""),
        (
            escritura,
            "test_frontmatter_external_allow_is_not_rendered_by_opencode",
            "hija",
        ),
        (
            escritura,
            "test_frontmatter_external_allow_renders_when_injected_in_config",
            "hija",
        ),
        (escritura, "test_real_opencode_auditor_permissions_from_repo_root", ""),
        (despacho, "test_real_agent_listing_helper_blocks_without_agent", ""),
        (despacho, "test_210a_verificador_is_listed_by_real_opencode_metadata", ""),
        (despacho, "test_210a_verificador_permissions_are_effectively_read_only", ""),
    ],
    ids=[
        "destino",
        "no_aparece",
        "inyectado",
        "auditor_motor",
        "sin_agente",
        "listado",
        "permisos",
    ],
)


@_LAS_SIETE
def test_251i_las_siete_siembran_antes_de_llamar(
    modulo, nombre: str, hija: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """i-04: ninguna de las siete llama a OpenCode sin haber sembrado su carpeta."""

    def siembra(
        raiz: Path, _version: str, _origen: Path | None = None, abajo: str = ""
    ) -> Path:
        assert (raiz, abajo) == (tmp_path, hija), "i-04: siembra su propia carpeta"
        raise _SembradoError

    def llamada(*_args: object, **_kwargs: object) -> None:
        pytest.fail("i-04: llama a un proceso antes de sembrar")

    monkeypatch.setattr(modulo, "_opencode_bin", lambda: "opencode-de-juguete")
    monkeypatch.setattr(modulo, "version_opencode", lambda _ejecutable: "9.9.9")
    monkeypatch.setattr(modulo, "proyecto_opencode", siembra)
    monkeypatch.setattr("subprocess.run", llamada)
    with pytest.raises(_SembradoError):
        getattr(modulo, nombre)(tmp_path)


@_LAS_SIETE
def test_251i_las_siete_comprueban_despues_de_llamar(
    modulo, nombre: str, hija: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """i-04: las siete llaman a OpenCode en su carpeta y luego miran si instalo."""
    carpetas = []
    comprobadas = []

    def llamada(orden: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert orden == ["opencode-de-juguete", "agent", "list"], "i-04: orden"
        carpetas.append(Path(str(kwargs["cwd"])))
        listado = "auditor (primary)\n  []\nverificador (primary)\n  []\n"
        return subprocess.CompletedProcess(orden, 0, stdout=listado, stderr="")

    def comprueba(raiz: Path) -> None:
        comprobadas.append((raiz, list(carpetas)))
        raise _ComprobadoError

    monkeypatch.setattr(modulo, "_opencode_bin", lambda: "opencode-de-juguete")
    monkeypatch.setattr(modulo, "version_opencode", lambda _ejecutable: "9.9.9")
    monkeypatch.setattr(modulo, "proyecto_opencode", lambda raiz, *_args: raiz)
    monkeypatch.setattr(modulo, "exige_sin_instalar", comprueba)
    monkeypatch.setattr("subprocess.run", llamada)
    # Sin la comprobacion, la prueba sigue con un listado de juguete y cae en otra
    # asercion: se callan las dos y solo cuenta si comprobo, donde y tras que llamadas.
    with contextlib.suppress(_ComprobadoError, AssertionError):
        getattr(modulo, nombre)(tmp_path)
    assert comprobadas == [(tmp_path, [tmp_path / hija])], (
        "i-04: llama una vez en su carpeta y luego comprueba esa misma"
    )


@pytest.mark.parametrize("reglas", [None, []], ids=["no_listado", "lista_vacia"])
def test_251i_sin_reglas_no_se_da_por_bueno(
    reglas: list[dict] | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """i-06: si OpenCode no lista al auditor, «no aparece el allow» no es un verde."""
    monkeypatch.setattr(escritura, "_reglas_reales", lambda *_args: reglas)
    with pytest.raises(AssertionError, match="i-06"):
        escritura.test_frontmatter_external_allow_is_not_rendered_by_opencode(tmp_path)
