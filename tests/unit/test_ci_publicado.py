"""Pruebas del control de CI de las publicaciones.

Before: cada caso prepara un vuelo temporal y respuestas deterministas.
During: ejecuta ``ci_publicado.revisa`` con todas las órdenes dobladas.
After: comprueba las líneas, rc, estado persistido y órdenes observadas.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from scripts.flight import ci_publicado as ci


# Datos reales recortados: registro del run 51997596898 y pasos de los runs
# 52258027175 (corte) y 50275170148 (caida).
_TRAMOS = (
    "##[group]Run uv run python scripts/run_pytest_safe.py --level all",
    "23000 passed, 546 skipped, 62 deselected in {suite}",
    "##[group]Run uv run python scripts/run_pytest_safe.py --level unit "
    '--xdist-workers auto --allow-full-unit "CI quality-gates"',
    "5 failed, 23037 passed, 548 skipped in {paralelo}",
    "##[group]Run set +e",
    "\x1b[36;1muv run python scripts/run_pytest_safe.py --level unit "
    '--allow-full-unit "CI quality-gates: job eval" -- -m eval -q\x1b[0m',
    "3 failed, 57 passed, 2 skipped, 23547 deselected in {eval}",
)
_DURACIONES = {
    "3.11": {
        "suite": "3035.23s (0:50:35)",
        "paralelo": "1811.67s (0:30:11)",
        "eval": "180.03s (0:03:00)",
    },
    "3.10": {
        "suite": "2158.06s (0:35:58)",
        "paralelo": "1254.65s (0:20:54)",
        "eval": "149.99s (0:02:29)",
    },
}
REGISTRO = "\n".join(
    f"quality-gates ({version})\tUNKNOWN STEP\t2026-12-26T20:23:20.3235994Z "
    + tramo.format(**duraciones)
    for version, duraciones in _DURACIONES.items()
    for tramo in _TRAMOS
)


def _job(version: str, final: str, *finales: str) -> dict:
    """Before: finales trae la conclusion de los pasos 10, 11, 12 y limpieza.
    During: antepone los nueve primeros, que acabaron bien.
    After: devuelve un job con la forma de ``gh run view --json jobs``.
    """
    nombres = (
        "Set up job",
        "Run actions/checkout@v5",
        "Install uv",
        f"Set up Python {version}",
        "Install dependencies",
        "Run Ruff Format Check",
        "Run Ruff Lint Check",
        "Install opencode",
        "Install gitleaks",
        "Run Pytest Safe",
        "Run Pytest (xdist pilot, non-blocking)",
        "Run Pytest (eval, non-blocking)",
        f"Post Set up Python {version}",
        "Post Install uv",
        "Post Run actions/checkout@v5",
        "Complete job",
    )
    conclusiones = ("success",) * 9 + finales
    return {
        "name": f"quality-gates ({version})",
        "conclusion": final,
        "steps": [
            {"name": nombre, "conclusion": conclusion}
            for nombre, conclusion in zip(nombres, conclusiones, strict=True)
        ],
    }


_BIEN, _NO, _MAL, _FUERA = "success", "skipped", "failure", "cancelled"
CORTE = json.dumps(
    {
        "jobs": [
            _job("3.10", _MAL, _BIEN, _BIEN, _NO, _NO, _NO, _NO, _BIEN),
            _job("3.11", _BIEN, *[_BIEN] * 7),
        ]
    }
)
CAIDA = json.dumps(
    {
        "jobs": [
            _job("3.10", _MAL, _MAL, _NO, _NO, _NO, _NO, _BIEN, _BIEN),
            _job("3.11", _FUERA, _FUERA, _NO, _NO, _NO, _NO, _BIEN, _BIEN),
        ]
    }
)

A, B, D = "a" * 40, "b" * 40, "d" * 40
H = 3600.0


def _run(
    sha: str,
    status: str = "completed",
    conclusion: str | None = "success",
    i: int = 1,
    intento: int = 1,
    **extra: object,
) -> dict:
    """Before: recibe la identidad y el estado de un run sintético.
    During: construye todos los campos que revisa el control.
    After: devuelve un run JSON-compatible.
    """
    return {
        "databaseId": i,
        "attempt": intento,
        "status": status,
        "conclusion": conclusion,
        "headSha": sha,
        "headBranch": "main",
        "workflowName": "Quality Gates",
        **extra,
    }


class Mundo:
    """Vuelo sintético con GitHub y git observables, sin red ni escritura externa."""

    def __init__(self, tmp_path: Path) -> None:
        """Before: tmp_path es un directorio temporal vacío.
        During: crea el vuelo y las respuestas por defecto.
        After: corre puede contestar todas las órdenes del control.
        """
        self.flight = tmp_path / "vuelo"
        self.flight.mkdir()
        self.sha = {"motor": A, "destino": D}
        self.runs = {A: [_run(A)], D: [_run(D, i=9)]}
        self.gh = 0
        self.log = (0, REGISTRO)
        self.pasos = (0, CAIDA)
        self.pedidas: list[list[str]] = []
        self.url = "https://github.com/x/{}.git"
        self.fuera: set[str] = set()
        self.vio: str = ""

    def corre(self, orden: list[str]) -> tuple[int | None, str]:
        """Before: orden es una consulta de git o gh.
        During: registra la consulta y devuelve el fixture correspondiente.
        After: ninguna consulta sale del proceso ni modifica un repositorio.
        """
        self.pedidas.append(list(orden))
        if orden[0] == "git":
            nombre = "destino" if orden[2] == str(self.flight) else "motor"
            if nombre in self.fuera:
                return 128, "fatal"
            if "rev-parse" in orden:
                return 0, self.sha[nombre] + "\n"
            return 0, self.url.format(nombre) + "\n"
        if self.gh:
            return self.gh, "sin red"
        if "--attempt" in orden:
            return self.pasos
        if "view" in orden:
            return self.log
        sha = orden[orden.index("--commit") + 1]
        return 0, json.dumps(self.runs.get(sha, []))

    def mira(
        self, ahora: float = 0.0, rol: str = "coordinadora"
    ) -> tuple[list[str], int]:
        """Before: el control puede consultar el vuelo temporal.
        During: vacía la traza y mira ambos repositorios con el doble.
        After: guarda exactamente lo observado y devuelve líneas y rc.
        """
        self.pedidas = []
        lineas, rc = ci.revisa(rol, self.flight, Path("motor"), ahora, self.corre)
        self.vio = repr((rc, lineas, self.pedidas))
        return lineas, rc

    def listas(self) -> list[list[str]]:
        """Before: pedidas contiene la última mirada.
        During: selecciona las órdenes gh run list.
        After: devuelve esas órdenes sin alterar la traza.
        """
        return [orden for orden in self.pedidas if "list" in orden]

    def ve(self) -> list[list[str]]:
        """Before: pedidas contiene la última mirada.
        During: selecciona gh run view del registro, no pasos.
        After: devuelve esas órdenes sin alterar la traza.
        """
        return [
            orden
            for orden in self.pedidas
            if "view" in orden and "--attempt" not in orden
        ]

    def vp(self) -> list[list[str]]:
        """Before: pedidas contiene la última mirada.
        During: selecciona gh run view de pasos.
        After: devuelve esas órdenes sin alterar la traza.
        """
        return [orden for orden in self.pedidas if "--attempt" in orden]


def test_195b_p01_verde(tmp_path) -> None:
    """Dos runs success terminados producen dos líneas VERDE y rc cero."""
    mundo = Mundo(tmp_path)

    lineas, rc = mundo.mira()

    assert rc == 0, mundo.vio
    assert len(lineas) == 2, mundo.vio
    assert all("VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p01_a_mano(tmp_path, monkeypatch, capsys) -> None:
    """main imprime la mirada y reenvía sus argumentos como coordinadora."""
    recibidos = []

    def falsa(rol, vuelo, motor):
        recibidos.append((rol, vuelo, motor))
        return ["PENDIENTE ci motor x"], 1

    monkeypatch.setattr(ci, "revisa", falsa)

    rc = ci.main(["--flight-dir", str(tmp_path), "--motor-root", "motor"])
    salida = capsys.readouterr().out
    vio = repr((rc, salida))

    assert rc == 1, vio
    assert salida == "PENDIENTE ci motor x\n", vio
    assert recibidos == [("coordinadora", tmp_path, Path("motor"))], vio


@pytest.mark.parametrize(
    "conclusion", ["failure", "cancelled", "timed_out", "skipped", "neutral"]
)
def test_195b_p01_rojos(tmp_path, conclusion) -> None:
    """Toda conclusión terminada distinta de success conserva el rojo."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, conclusion=conclusion)]

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any("AVISO ci-rojo motor" in linea for linea in lineas), mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p02_en_curso(tmp_path) -> None:
    """Un run en curso queda pendiente y pesa en el rc."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, status="in_progress", conclusion="")]

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any(
        "PENDIENTE ci motor" in linea and "en curso" in linea for linea in lineas
    ), mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p02_sin_conclusion(tmp_path) -> None:
    """Un run terminado sin conclusión no es verde."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, conclusion=None)]

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any("PENDIENTE ci motor" in linea for linea in lineas), mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p02_sin_run(tmp_path) -> None:
    """La ausencia de run queda pendiente."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = []

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any(
        "PENDIENTE ci motor" in linea and "no tiene run" in linea for linea in lineas
    ), mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p02_gh_no_contesta(tmp_path) -> None:
    """Un error de gh deja ambos repositorios pendientes."""
    mundo = Mundo(tmp_path)
    mundo.gh = 4

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert (
        sum("PENDIENTE" in linea and "gh no contesta" in linea for linea in lineas) == 2
    ), mundo.vio
    assert not any("VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p02_sin_referencia(tmp_path) -> None:
    """Una referencia ilegible invalida solo el repositorio afectado."""
    mundo = Mundo(tmp_path)
    mundo.fuera = {"motor"}

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any("NO_MEDIDO ci motor" in linea for linea in lineas), mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p02_direccion_ajena(tmp_path) -> None:
    """Un remoto ajeno no se imprime ni se considera medible."""
    mundo = Mundo(tmp_path)
    mundo.url = "https://<clave>@otro.sitio/{}.git"

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert sum("NO_MEDIDO" in linea for linea in lineas) == 2, mundo.vio
    assert not any("otro.sitio" in linea for linea in lineas), mundo.vio


def test_195b_p02_referencia_perdida(tmp_path) -> None:
    """Tras un verde, perder la referencia impide reutilizarlo."""
    mundo = Mundo(tmp_path)
    mundo.mira()
    mundo.fuera = {"motor"}

    lineas, rc = mundo.mira(900.0)

    assert rc == 1, mundo.vio
    assert any("NO_MEDIDO ci motor" in linea for linea in lineas), mundo.vio
    assert not any("CI motor" in linea for linea in lineas), mundo.vio
    assert any("CI destino" in linea for linea in lineas), mundo.vio


@pytest.mark.parametrize(
    "contenido",
    [
        "{",
        "[]",
        '{"motor": {}}',
        '{"motor": {"a": {}}, "destino": {}}',
    ],
    ids=["roto", "lista", "sin_destino", "ficha_vacia"],
)
def test_195b_p02_estado_ilegible(tmp_path, contenido) -> None:
    """El estado ilegible no se pisa y devuelve no medido."""
    mundo = Mundo(tmp_path)
    estado = mundo.flight / ci.ESTADO
    estado.write_text(contenido, encoding="utf-8")

    lineas, rc = mundo.mira()
    nombres = sorted(path.name for path in mundo.flight.iterdir())

    assert rc == 1, mundo.vio
    assert any("NO_MEDIDO ci estado ilegible" in linea for linea in lineas), mundo.vio
    assert estado.read_text(encoding="utf-8") == contenido, nombres


@pytest.mark.parametrize(
    "caso", ["ausente", "rc", "tope"], ids=["ausente", "rc", "tope"]
)
def test_195b_p02_orden_que_falla(monkeypatch, caso) -> None:
    """corre_orden traduce ejecutable ausente, rc de stderr y timeout."""
    if caso == "ausente":
        orden = ["no-existe-195b"]
        esperado = (None, "FileNotFoundError")
    elif caso == "rc":
        orden = [
            sys.executable,
            "-c",
            "import sys; print('uno\\ndos', file=sys.stderr); sys.exit(3)",
        ]
        esperado = (3, "uno")
    else:
        monkeypatch.setattr(ci, "TOPE_S", 0.5)
        orden = [sys.executable, "-c", "import time; time.sleep(30)"]
        esperado = (None, "TimeoutExpired")

    resultado = ci.corre_orden(orden)

    assert resultado == esperado, resultado


@pytest.mark.parametrize(
    "campo,valor",
    [("headSha", B), ("headBranch", "ci/prueba"), ("workflowName", "Security Audit")],
    ids=["sha", "rama", "flujo"],
)
def test_195b_p03_otro_run(tmp_path, campo, valor) -> None:
    """Un run con identidad distinta al filtro queda pendiente."""
    mundo = Mundo(tmp_path)
    run = _run(A)
    run[campo] = valor
    mundo.runs[A] = [run]

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any("PENDIENTE ci motor" in linea for linea in lineas), mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p03_cuenta_el_ultimo(tmp_path) -> None:
    """Entre varios runs compatibles cuenta el último por id."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, i=1), _run(A, conclusion="failure", i=2)]

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any(
        "AVISO ci-rojo motor" in linea and "run 2" in linea for linea in lineas
    ), mundo.vio


def test_195b_p04_repetido(tmp_path) -> None:
    """Un rojo se vuelve a consultar y puede salir verde en otro intento."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, conclusion="failure")]
    mundo.mira()
    mundo.runs[A] = [_run(A, intento=2)]

    lineas, rc = mundo.mira(H)

    assert rc == 0, mundo.vio
    assert any(
        "motor" in linea and "VERDE" in linea and "intento 2" in linea
        for linea in lineas
    ), mundo.vio


def test_195b_p04_rojo_sin_red(tmp_path) -> None:
    """Un rojo conserva su aviso si la siguiente consulta no tiene red."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, conclusion="failure")]
    mundo.mira()
    mundo.gh = 4

    lineas, rc = mundo.mira(H)

    assert rc == 1, mundo.vio
    assert any("AVISO ci-rojo motor" in linea for linea in lineas), mundo.vio


def test_195b_p05_aparte(tmp_path) -> None:
    """El registro del motor cuenta aparte sin cambiar el rc verde."""
    mundo = Mundo(tmp_path)

    lineas, rc = mundo.mira()

    assert rc == 0, mundo.vio
    assert any(
        "motor" in linea and "paralelo 5+5, eval 3+3" in linea for linea in lineas
    ), mundo.vio
    assert not any("destino" in linea and "no bloquean" in linea for linea in lineas), (
        mundo.vio
    )


def test_195b_p05_registro_ilegible(tmp_path) -> None:
    """Un registro ilegible conserva verde y se intenta como máximo tres veces."""
    mundo = Mundo(tmp_path)
    mundo.log = (0, "otra cosa")

    for intento in range(5):
        lineas, rc = mundo.mira(intento * 900.0)
        registros = [orden for orden in mundo.pedidas if "--log" in orden]
        assert rc == 0, mundo.vio
        assert any(
            "motor" in linea and "VERDE" in linea and "NO MEDIDO" in linea
            for linea in lineas
        ), mundo.vio
        assert len(registros) == (1 if intento < 3 else 0), mundo.vio


def test_195b_p06_una_vez(tmp_path) -> None:
    """Un verde no vuelve a pedir ni el run ni el registro."""
    mundo = Mundo(tmp_path)
    mundo.mira()

    lineas, rc = mundo.mira(900.0)

    assert rc == 0, mundo.vio
    assert any(
        "motor" in linea and "VERDE" in linea and "paralelo 5+5" in linea
        for linea in lineas
    ), mundo.vio
    assert not mundo.listas(), mundo.vio
    assert not [
        orden for orden in mundo.pedidas if orden[0] == "gh" and "view" in orden
    ], mundo.vio


def test_195b_p07_hereda_y_sale_rojo(tmp_path) -> None:
    """Una publicación pendiente se hereda mientras aparece otra."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, status="in_progress", conclusion="")]
    mundo.mira()
    mundo.sha["motor"] = B
    mundo.runs[B] = [_run(B, status="queued", conclusion="", i=3)]

    lineas, rc = mundo.mira(900.0)
    assert rc == 1, mundo.vio
    assert any("PENDIENTE ci motor aaaa" in linea for linea in lineas), mundo.vio
    assert any("PENDIENTE ci motor bbbb" in linea for linea in lineas), mundo.vio

    mundo.runs[A] = [_run(A, conclusion="failure")]
    lineas, rc = mundo.mira(1800.0)
    assert rc == 1, mundo.vio
    assert any("AVISO ci-rojo motor aaaa" in linea for linea in lineas), mundo.vio

    lineas, rc = mundo.mira(2700.0)
    assert rc == 1, mundo.vio
    assert not any("aaaa" in linea for linea in lineas), mundo.vio
    assert any("PENDIENTE ci motor bbbb" in linea for linea in lineas), mundo.vio


def test_195b_p07_la_vieja_sale_verde(tmp_path) -> None:
    """Una publicación vieja verde se muestra una vez antes de soltarse."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, status="in_progress", conclusion="")]
    mundo.mira()
    mundo.sha["motor"] = B
    mundo.runs[B] = [_run(B, status="queued", conclusion="", i=3)]
    mundo.mira(900.0)
    mundo.runs[A] = [_run(A)]

    lineas, rc = mundo.mira(1800.0)
    assert rc == 1, mundo.vio
    assert any("CI motor aaaa" in linea and "VERDE" in linea for linea in lineas), (
        mundo.vio
    )
    assert any("PENDIENTE ci motor bbbb" in linea for linea in lineas), mundo.vio

    lineas, rc = mundo.mira(2700.0)
    assert rc == 1, mundo.vio
    assert not any("aaaa" in linea for linea in lineas), mundo.vio


def test_195b_p08_seis_horas(tmp_path) -> None:
    """Una espera supera el aviso de seis horas sin dejar de consultar."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = []
    lineas, rc = mundo.mira(0.0)
    assert rc == 1, mundo.vio
    lineas, rc = mundo.mira(5.9 * H)
    assert rc == 1, mundo.vio
    assert any("PENDIENTE ci motor" in linea for linea in lineas), mundo.vio
    lineas, rc = mundo.mira(6 * H)
    assert rc == 1, mundo.vio
    assert any("AVISO ci-sin-resultado motor" in linea for linea in lineas), mundo.vio
    for horas in (24, 30):
        lineas, rc = mundo.mira(horas * H)
        assert rc == 1, mundo.vio
        assert any("AVISO ci-sin-resultado motor" in linea for linea in lineas), (
            mundo.vio
        )
    mundo.runs[A] = [_run(A)]
    lineas, rc = mundo.mira(31 * H)
    assert rc == 0, mundo.vio
    assert any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p08_sustituida(tmp_path) -> None:
    """Una publicación sustituida se suelta después de 24 horas avisadas."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = []
    mundo.mira(0.0)
    mundo.sha["motor"] = B
    mundo.runs[B] = [_run(B, i=3)]
    for horas in (6, 23.9):
        lineas, rc = mundo.mira(horas * H)
        assert rc == 1, mundo.vio
        assert any("AVISO ci-sin-resultado motor aaaa" in linea for linea in lineas), (
            mundo.vio
        )
    lineas, rc = mundo.mira(24 * H)
    assert rc == 1, mundo.vio
    assert any("aaaa" in linea for linea in lineas), mundo.vio
    lineas, rc = mundo.mira(25 * H)
    assert rc == 0, mundo.vio
    assert not any("aaaa" in linea for linea in lineas), mundo.vio
    assert any("motor bbbb" in linea and "VERDE" in linea for linea in lineas), (
        mundo.vio
    )


def test_195b_p09_supervisora(tmp_path) -> None:
    """La supervisora no consulta CI ni crea estado."""
    mundo = Mundo(tmp_path)

    lineas, rc = mundo.mira(rol="supervisora")

    assert (lineas, rc) == ([], 0), mundo.vio
    assert not mundo.pedidas, mundo.vio
    assert not list(mundo.flight.iterdir()), mundo.vio


def test_195b_p10_solo_lee(tmp_path) -> None:
    """La primera mirada usa exactamente las cuatro órdenes git y tres gh."""
    mundo = Mundo(tmp_path)
    mundo.mira()
    esperado = [
        [
            "git",
            "-C",
            "motor",
            "rev-parse",
            "--verify",
            "refs/remotes/origin/main",
        ],
        ["git", "-C", "motor", "remote", "get-url", "origin"],
        [
            "gh",
            "run",
            "list",
            "-R",
            "x/motor",
            "--workflow",
            "Quality Gates",
            "--branch",
            "main",
            "--commit",
            A,
            "--json",
            "databaseId,attempt,status,conclusion,headSha,headBranch,workflowName",
        ],
        ["gh", "run", "view", "1", "-R", "x/motor", "--log"],
        [
            "git",
            "-C",
            str(mundo.flight),
            "rev-parse",
            "--verify",
            "refs/remotes/origin/main",
        ],
        ["git", "-C", str(mundo.flight), "remote", "get-url", "origin"],
        [
            "gh",
            "run",
            "list",
            "-R",
            "x/destino",
            "--workflow",
            "Quality Gates",
            "--branch",
            "main",
            "--commit",
            D,
            "--json",
            "databaseId,attempt,status,conclusion,headSha,headBranch,workflowName",
        ],
    ]

    assert mundo.pedidas == esperado, mundo.vio
    assert sorted(path.name for path in mundo.flight.iterdir()) == [
        "ci_publicado.json"
    ], sorted(path.name for path in mundo.flight.iterdir())


def test_195b_p11_corte(tmp_path) -> None:
    """Un corte sin paso bloqueante caído explica el último paso y sigue rojo."""
    mundo = Mundo(tmp_path)
    mundo.pasos = (0, CORTE)
    mundo.runs[A] = [_run(A, conclusion="failure")]

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any("AVISO ci-rojo motor" in linea for linea in lineas), mundo.vio
    assert any(
        "los 10 pasos que bloquean acabaron bien" in linea for linea in lineas
    ), mundo.vio
    assert any(
        "el ultimo que corrio, 'Run Pytest (xdist pilot, non-blocking)'" in linea
        for linea in lineas
    ), mundo.vio
    assert any("gh run view 1 -R x/motor --log-failed" in linea for linea in lineas), (
        mundo.vio
    )
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio
    assert not any("cayo" in linea for linea in lineas), mundo.vio
    otro_job = [linea for linea in lineas if "quality-gates (3.11)" in linea]
    assert not otro_job, mundo.vio
    lineas, rc = mundo.mira(900.0)
    assert rc == 1, mundo.vio
    assert any("acabaron bien" in linea for linea in lineas), mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p11_caida(tmp_path) -> None:
    """Un fallo bloqueante nombra los pasos caídos y mantiene rojo."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, conclusion="failure")]

    lineas, rc = mundo.mira()

    assert rc == 1, mundo.vio
    assert any(
        "quality-gates (3.10): cayo 'Run Pytest Safe' (failure)" in linea
        for linea in lineas
    ), mundo.vio
    assert any(
        "quality-gates (3.11): cayo 'Run Pytest Safe' (cancelled)" in linea
        for linea in lineas
    ), mundo.vio
    corte = [linea for linea in lineas if "acabaron bien" in linea]
    assert not corte, mundo.vio
    assert not any("motor" in linea and "VERDE" in linea for linea in lineas), mundo.vio


def test_195b_p11_una_vez_por_intento(tmp_path) -> None:
    """Los pasos se piden una vez por intento y no se repite el intento anterior."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, conclusion="failure")]
    mundo.mira()
    assert len(mundo.vp()) == 1, mundo.vio
    assert mundo.vp()[0][-4:] == ["--attempt", "1", "--json", "jobs"], mundo.vio
    lineas, rc = mundo.mira(900.0)
    assert rc == 1, mundo.vio
    assert not mundo.vp(), mundo.vio
    assert any(
        "AVISO ci-rojo motor" in linea and "cayo 'Run Pytest Safe'" in linea
        for linea in lineas
    ), mundo.vio
    mundo.pasos = (0, CORTE)
    mundo.runs[A] = [_run(A, conclusion="failure", intento=2)]
    lineas, rc = mundo.mira(1800.0)
    assert rc == 1, mundo.vio
    assert len(mundo.vp()) == 1, mundo.vio
    assert mundo.vp()[0][-4:] == ["--attempt", "2", "--json", "jobs"], mundo.vio
    assert any("intento 2" in linea and "acabaron bien" in linea for linea in lineas), (
        mundo.vio
    )
    assert not any("cayo" in linea for linea in lineas), mundo.vio


def test_195b_p11_saltado(tmp_path) -> None:
    """Un saltado anterior no tapa una caída y solo saltados dicen no corrió."""
    mundo = Mundo(tmp_path)

    def job(*conclusiones):
        return 0, json.dumps(
            {
                "jobs": [
                    {
                        "name": "x",
                        "conclusion": "failure",
                        "steps": [
                            {"name": nombre, "conclusion": final}
                            for nombre, final in conclusiones
                        ],
                    }
                ]
            }
        )

    mundo.runs[A] = [_run(A, conclusion="failure")]
    mundo.pasos = job(("Uno", "skipped"), ("Dos", "failure"), ("Tres", "skipped"))
    lineas, rc = mundo.mira()
    assert rc == 1, mundo.vio
    assert any("x: cayo 'Dos' (failure)" in linea for linea in lineas), mundo.vio
    assert not any("Uno" in linea for linea in lineas), mundo.vio
    mundo.runs[A] = [_run(A, conclusion="failure", intento=2)]
    mundo.pasos = job(("Uno", "success"), ("Dos", "skipped"))
    lineas, rc = mundo.mira()
    assert rc == 1, mundo.vio
    assert any("x: no corrio 'Dos' (skipped)" in linea for linea in lineas), mundo.vio
    assert not any("cayo" in linea for linea in lineas), mundo.vio
    assert not any("acabaron bien" in linea for linea in lineas), mundo.vio


@pytest.mark.parametrize(
    "respuesta",
    [
        (1, "sin red"),
        (0, "no es json"),
        (0, "{}"),
        (0, '{"jobs": []}'),
        (0, '{"jobs": [{"name": "x", "conclusion": "failure", "steps": []}]}'),
        (0, "[]"),
    ],
    ids=["sin_red", "no_json", "sin_jobs", "jobs_vacios", "sin_pasos", "lista"],
)
def test_195b_p11_pasos_ilegibles(tmp_path, respuesta) -> None:
    """Los pasos ilegibles dejan rojo, avisan y se reintentan."""
    mundo = Mundo(tmp_path)
    mundo.runs[A] = [_run(A, conclusion="failure")]
    mundo.pasos = respuesta

    lineas, rc = mundo.mira()
    assert rc == 1, mundo.vio
    assert any(
        "AVISO ci-rojo motor" in linea and "pasos NO MEDIDOS" in linea
        for linea in lineas
    ), mundo.vio
    assert len(mundo.vp()) == 1, mundo.vio
    mundo.pasos = (0, CAIDA)
    lineas, rc = mundo.mira()
    assert rc == 1, mundo.vio
    assert any("cayo 'Run Pytest Safe'" in linea for linea in lineas), mundo.vio
    mundo.pasos = (1, "sin red")
    mundo.runs[A] = [_run(A, conclusion="failure", intento=2)]
    lineas, rc = mundo.mira()
    assert rc == 1, mundo.vio
    assert any(
        "intento 2" in linea and "pasos NO MEDIDOS" in linea for linea in lineas
    ), mundo.vio
    assert not any("cayo" in linea for linea in lineas), mundo.vio
