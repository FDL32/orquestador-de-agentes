"""Pruebas del censo podado de fichas de worktrees (WOT-2026-470).

Before: cada prueba crea un repositorio Git temporal y un worktree elegible.
During: ejecuta la misma CLI ``--check-ficha`` que usa produccion.
After: verifica que solo se excluyen los tres nombres de directorio
    contratados y que el resto del arbol mantiene el veredicto de colision.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts import check_backlog_admission as cba


TICKET = "WOT-2026-470"
FICHA = (
    "redactada_por: co\n"
    "carril: E\n"
    "| Clausula | Estado | Evidencia |\n"
    "|---|---|---|\n" + "".join(f"| L{i} | cumple | medida |\n" for i in range(1, 11))
)


def _git(cwd: Path, *args: str) -> None:
    """Ejecuta una operacion Git del fixture.

    Before: ``cwd`` pertenece al fixture temporal y ``args`` es una orden
        Git necesaria para preparar o retirar su worktree.
    During: ejecuta Git con salida capturada y exige exito.
    After: la operacion termina sin salida en el test o deja una excepcion
        diagnostica de ``subprocess``.
    """
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    """Crea un repositorio minimo con rama principal y ficha candidata.

    Before: ``tmp_path`` es un directorio temporal vacio.
    During: inicializa Git, configura la identidad de commit y escribe la
        ficha que se evaluara desde la rama principal.
    After: devuelve un repo cuya ficha candidata existe y cuyo HEAD es valido.
    """
    repo = tmp_path / "motor"
    (repo / ".agent" / "collaboration").mkdir(parents=True)
    _git(tmp_path, "init", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "builder@example.com")
    _git(repo, "config", "user.name", "Builder Test")
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
    ficha.write_text(FICHA, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _new_sibling(repo: Path, tmp_path: Path) -> Path:
    """Crea un worktree ``triaje/*`` que el censo debe inspeccionar.

    Before: ``repo`` es el repositorio principal del fixture.
    During: crea el worktree hermano desde el commit actual con una rama
        elegible para el censo de colisiones.
    After: devuelve el directorio del worktree listo para escribir archivos.
    """
    sibling = tmp_path / "triaje-sibling"
    _git(repo, "worktree", "add", "-b", "triaje/censo-podado", str(sibling))
    return sibling


@pytest.mark.parametrize(
    "relative",
    (
        Path(".agent/collaboration"),
        Path("tests/sandbox"),
        Path("docs"),
        Path("."),
    ),
)
def test_t03_censo_conserva_colisiones_fuera_de_directorios_podados(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    relative: Path,
) -> None:
    """t-03: detecta fichas duplicadas en todas las rutas no podadas."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = _init_repo(tmp_path)
    sibling = _new_sibling(repo, tmp_path)
    try:
        (sibling / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").unlink()
        duplicate_dir = sibling / relative
        duplicate_dir.mkdir(parents=True, exist_ok=True)
        duplicate = duplicate_dir / f"FICHA_{TICKET}.md"
        duplicate.write_text(FICHA, encoding="utf-8")

        ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])
        output = capsys.readouterr().out
    finally:
        _git(repo, "worktree", "remove", "--force", str(sibling))

    assert rc == 1
    assert "VEREDICTO: FICHA_ID_COLISION" in output
    assert str(duplicate) in output


@pytest.mark.parametrize("pruned", (".venv", ".git", "node_modules"))
def test_t01_t02_ficha_bajo_directorio_podado_no_cuenta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pruned: str,
) -> None:
    """t-01/t-02: no desciende bajo los tres nombres contratados."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = _init_repo(tmp_path)
    sibling = _new_sibling(repo, tmp_path)
    try:
        (sibling / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").unlink()
        duplicate = sibling / "nested" / pruned / "a" / "b" / f"FICHA_{TICKET}.md"
        duplicate.parent.mkdir(parents=True)
        duplicate.write_text(FICHA, encoding="utf-8")

        ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])
        output = capsys.readouterr().out
    finally:
        _git(repo, "worktree", "remove", "--force", str(sibling))

    assert rc == 0
    assert "VEREDICTO: FICHA_ID_COLISION" not in output


def test_t04_symlink_colgante_no_lanza_excepcion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """t-04: un symlink colgante no rompe el recorrido del worktree."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = _init_repo(tmp_path)
    sibling = _new_sibling(repo, tmp_path)
    try:
        (sibling / ".agent" / "collaboration" / f"FICHA_{TICKET}.md").unlink()
        dangling = sibling / "dangling-directory"
        try:
            dangling.symlink_to(sibling / "missing-target", target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"el sistema no permite crear symlinks: {exc}")

        ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET}.md"
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])
        output = capsys.readouterr().out
    finally:
        _git(repo, "worktree", "remove", "--force", str(sibling))

    assert rc == 0
    assert "VEREDICTO: FICHA_ID_COLISION" not in output


TICKET_266E = "WOT-2026-589a"


def _repo_266e(tmp_path: Path) -> Path:
    """Crea un repositorio Git real con una ficha base para WOT-2026-266e.

    Before: ``tmp_path`` es un directorio temporal disponible para el fixture.
    During: inicializa Git y hace un commit usando identidad solo por comando.
    After: devuelve ``tmp_path / "motor"`` con un HEAD valido y la ficha base.
    """
    repo = tmp_path / "motor"
    (repo / ".agent" / "collaboration").mkdir(parents=True)
    _git(
        tmp_path,
        "-c",
        "user.name=Builder Test",
        "-c",
        "user.email=builder@example.com",
        "init",
        "-b",
        "main",
        str(repo),
    )
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    ficha.write_bytes(FICHA.encode("ascii"))
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Builder Test",
        "-c",
        "user.email=builder@example.com",
        "commit",
        "-m",
        "base",
    )
    return repo


def _destino_266e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Crea D con cola y archivo que contienen solo otro ticket.

    Before: ``tmp_path`` es un directorio temporal y ``monkeypatch`` controla
        las variables de entorno de la prueba.
    During: crea las dos superficies de admision con cabeceras y filas validas.
    After: devuelve D y fija ``AGENT_PROJECT_ROOT`` a su ruta.
    """
    destino = tmp_path / "destino"
    collaboration = destino / ".agent" / "collaboration"
    archive = collaboration / "_archive"
    archive.mkdir(parents=True)
    header = "| Prioridad | Ticket | Titulo |\n|---|---|---|\n"
    row = "| Media | WOT-2026-999z | otro ticket |\n"
    (collaboration / "backlog.md").write_bytes((header + row).encode("ascii"))
    (archive / "backlog_done.md").write_bytes((header + row).encode("ascii"))
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destino))
    return destino


def _borrador_266e(
    destino: Path,
    relativa: str | Path,
    texto: str = FICHA,
    *,
    vuelo: str = "vuelo-a",
    nombre: str = f"FICHA_{TICKET_266E}.md",
) -> Path:
    """Escribe un borrador de ficha con bytes ASCII y finales LF.

    Before: ``destino`` es D y ``relativa`` identifica la carpeta bajo
        ``diseno``; ``texto`` contiene el borrador a escribir.
    During: crea la carpeta del vuelo y escribe exactamente los bytes del texto.
    After: devuelve la ruta absoluta del borrador creado.
    """
    folder = (
        destino / ".agent" / "runtime" / "flight" / vuelo / "diseno" / Path(relativa)
    )
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / nombre
    path.write_bytes(texto.encode("ascii"))
    return path


def _check_266e(
    repo: Path, ficha: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str]:
    """Ejecuta la CLI real de ``--check-ficha`` y captura su salida.

    Before: ``repo`` es el repositorio Git del fixture y ``ficha`` existe.
    During: invoca ``cba.main`` con las mismas opciones que producción.
    After: devuelve el código de salida y stdout completo de la invocación.
    """
    rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])
    return rc, capsys.readouterr().out


def _colisiones_266e(salida: str) -> list[str]:
    """Extrae todas las rutas de colisión en el orden emitido.

    Before: ``salida`` es stdout producido por ``--check-ficha``.
    During: conserva solo las líneas de veredicto de ficha y extrae su ruta.
    After: devuelve una lista completa, sin deduplicar ni reordenar rutas.
    """
    prefix = f"VEREDICTO: FICHA_ID_COLISION: {TICKET_266E} aparece en "
    return [
        line[len(prefix) :] for line in salida.splitlines() if line.startswith(prefix)
    ]


def test_266e_d01_otra_carpeta_choca(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-01: una ficha distinta en otra carpeta choca aunque no haya fila."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849")
    otra = _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n")

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == 1
    assert _colisiones_266e(salida) == [str(otra.resolve())]


@pytest.mark.parametrize(
    "nombre,esperado",
    (
        (f"FICHA_{TICKET_266E}_r2.md", 1),
        (f"FICHA_{TICKET_266E}.0123abcd.md", 1),
        (f"FICHA_{TICKET_266E}b.md", 0),
    ),
    ids=("guion_bajo", "punto", "id_mas_largo"),
)
def test_266e_d02_nombres(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nombre: str,
    esperado: int,
) -> None:
    """d-02: los sufijos contratados casan, pero no un ID mas largo."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849")
    otra = _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n", nombre=nombre)

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == esperado
    expected_collisions = [str(otra.resolve())] if esperado else []
    assert _colisiones_266e(salida) == expected_collisions


def test_266e_d03_otro_vuelo_misma_carpeta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-03: el mismo nombre de carpeta en otro vuelo sigue chocando."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849")
    otra = _borrador_266e(
        destino, "tr849", vuelo="campana-zeta", texto=FICHA + "nota: otra\n"
    )

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == 1
    assert _colisiones_266e(salida) == [str(otra.resolve())]


def test_266e_d04_misma_carpeta_con_subcarpeta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-04: una carpeta inmediata agrupa sus subcarpetas sin colisionar."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849")
    _borrador_266e(destino, "tr849/viejas/r1", texto=FICHA + "nota: otra\n")
    _borrador_266e(
        destino,
        "tr849",
        texto=FICHA + "nota: otra dos\n",
        nombre=f"FICHA_{TICKET_266E}_r1.md",
    )

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == 0
    assert _colisiones_266e(salida) == []


def test_266e_d04_sueltas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-04: las fichas sueltas comparten grupo, pero otra carpeta choca."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, ".")
    suelta = _borrador_266e(
        destino,
        ".",
        texto=FICHA + "nota: otra\n",
        nombre=f"FICHA_{TICKET_266E}_r1.md",
    )

    rc, salida = _check_266e(repo, evaluada, capsys)
    assert rc == 0
    assert _colisiones_266e(salida) == []

    otra = _borrador_266e(destino, "tr850", texto=FICHA + "nota: tercera\n")
    rc, salida = _check_266e(repo, evaluada, capsys)
    assert rc == 1
    assert suelta.exists()
    assert _colisiones_266e(salida) == [str(otra.resolve())]


@pytest.mark.parametrize("con_recibo", (False, True), ids=("sin_recibo", "con_recibo"))
def test_266e_d05_copia_identica(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    con_recibo: bool,
) -> None:
    """d-05: una copia identica en diseno no choca, con o sin recibo."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = destino / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    evaluada.write_bytes(FICHA.encode("ascii"))
    borrador = _borrador_266e(destino, "tr849")
    if con_recibo:
        cba.persistir_admision_recibo(evaluada, "conforme", 0)
        assert evaluada.read_bytes() != borrador.read_bytes()

    rc, salida = _check_266e(repo, evaluada, capsys)
    assert rc == 0
    assert _colisiones_266e(salida) == []

    otra = _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n")
    rc, salida = _check_266e(repo, evaluada, capsys)
    assert rc == 1
    assert _colisiones_266e(salida) == [str(otra.resolve())]


@pytest.mark.parametrize("superficie", ("cola", "archivo"), ids=("cola", "archivo"))
def test_266e_d06_con_fila_no_se_busca(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    superficie: str,
) -> None:
    """d-06: una fila en cada superficie evita el censo de diseno."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    relative = "backlog.md" if superficie == "cola" else "_archive/backlog_done.md"
    path = destino / ".agent" / "collaboration" / relative
    with path.open("ab") as stream:
        stream.write(f"| Alta | {TICKET_266E} | alta |\n".encode("ascii"))
    evaluada = _borrador_266e(destino, "tr849")
    _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n")

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == 0
    assert _colisiones_266e(salida) == []
    assert "FICHA_ID_SCAN_NO_MEDIBLE" not in salida


def test_266e_d06_con_fila_y_sin_diseno_no_avisa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-06: una fila sin carpetas de diseno no produce aviso de censo."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    with backlog.open("ab") as stream:
        stream.write(f"| Alta | {TICKET_266E} | alta |\n".encode("ascii"))
    evaluada = destino / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    evaluada.write_bytes(FICHA.encode("ascii"))

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == 0
    assert _colisiones_266e(salida) == []
    assert "FICHA_ID_SCAN_NO_MEDIBLE" not in salida


def test_266e_d07_mencion_en_prosa_no_exime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-07: una mencion en el titulo de otra fila no exime el ID."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_bytes(
        (
            "| Prioridad | Ticket | Titulo |\n|---|---|---|\n"
            f"| Media | WOT-2026-999z | se cita {TICKET_266E} |\n"
        ).encode("ascii")
    )
    evaluada = _borrador_266e(destino, "tr849")
    otra = _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n")

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == 1
    assert _colisiones_266e(salida) == [str(otra.resolve())]


@pytest.mark.parametrize(
    "cabecera, esperado",
    (
        ("borrador_previo: tr850\n", ["tr851"]),
        ("borrador_previo: tr850, tr851\n", []),
        ("## Notas\nborrador_previo: tr850, tr851\n", ["tr850", "tr851"]),
    ),
    ids=("una", "las_dos", "en_el_cuerpo"),
)
def test_266e_d08_borrador_previo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cabecera: str,
    esperado: list[str],
) -> None:
    """d-08: solo la cabecera borrador_previo exime carpetas nombradas."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849", texto=cabecera + FICHA)
    candidatas = {
        carpeta: _borrador_266e(destino, carpeta, texto=FICHA + f"nota: {carpeta}\n")
        for carpeta in ("tr850", "tr851")
    }

    rc, salida = _check_266e(repo, evaluada, capsys)

    assert rc == (1 if esperado else 0)
    assert _colisiones_266e(salida) == [
        str(candidatas[carpeta].resolve()) for carpeta in esperado
    ]


def test_266e_d09_una_linea_por_carpeta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-09: tres copias de una carpeta producen una sola colision y salida."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849")
    candidatas = [
        _borrador_266e(
            destino,
            "tr850",
            texto=FICHA + "nota: copia base\n",
        ),
        _borrador_266e(
            destino,
            "tr850",
            texto=FICHA + "nota: copia r1\n",
            nombre=f"FICHA_{TICKET_266E}_r1.md",
        ),
        _borrador_266e(
            destino,
            "tr850/viejas",
            texto=FICHA + "nota: copia vieja\n",
            nombre=f"FICHA_{TICKET_266E}.0123.md",
        ),
    ]

    rc, salida = _check_266e(repo, evaluada, capsys)
    lineas = salida.splitlines()
    salidas = [line for line in lineas if line.startswith("SALIDA:")]

    assert rc == 1
    assert _colisiones_266e(salida) == [str(sorted(candidatas)[0].resolve())]
    assert len(_colisiones_266e(salida)) == 1
    assert len(salidas) == 1
    assert "otro numero" in salidas[0]
    assert "borrador_previo" in salidas[0]


@pytest.mark.parametrize(
    "caso", ("sin_flight", "flight_sin_diseno"), ids=("sin_flight", "flight_sin_diseno")
)
def test_266e_d10_sin_carpetas_de_diseno(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caso: str,
) -> None:
    """d-10: sin carpetas de diseno emite un aviso medible y rc cero."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    if caso == "flight_sin_diseno":
        (destino / ".agent" / "runtime" / "flight" / "vuelo-a").mkdir(parents=True)
    evaluada = destino / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    evaluada.write_bytes(FICHA.encode("ascii"))

    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 0
    assert len(avisos) == 1
    assert "no hay carpetas de diseno" in avisos[0]


def test_266e_d10_un_vuelo_ilegible_no_tapa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-10: un vuelo ilegible avisa y conserva colisiones de otros sitios."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = repo / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    evaluada.write_bytes(FICHA.encode("ascii"))
    collaboration = destino / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    collaboration.write_bytes((FICHA + "nota: collaboration\n").encode("ascii"))
    _borrador_266e(destino, "tr850", vuelo="vuelo-a", texto=FICHA + "vuelo-a\n")
    otra = _borrador_266e(
        destino, "tr851", vuelo="vuelo-b", texto=FICHA + "nota: vuelo-b\n"
    )
    unreadable = destino / ".agent" / "runtime" / "flight" / "vuelo-a" / "diseno"
    original_walk = cba.os.walk

    def fake_walk(path: str | Path, *args: object, **kwargs: object):
        if Path(path).resolve() == unreadable.resolve():
            onerror = kwargs.get("onerror")
            if onerror is not None:
                onerror(PermissionError("vuelo-a ilegible"))
            return iter(())
        return original_walk(path, *args, **kwargs)

    monkeypatch.setattr(cba.os, "walk", fake_walk)
    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 1
    assert _colisiones_266e(salida) == [
        str(collaboration.resolve()),
        str(otra.resolve()),
    ]
    assert len(avisos) == 1
    assert "vuelo-a" in avisos[0]


def test_266e_d10_vuelo_sin_permiso_no_tapa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-10: un vuelo sin permiso avisa y conserva las demas colisiones."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = repo / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    evaluada.write_bytes(FICHA.encode("ascii"))
    collaboration = destino / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"
    collaboration.write_bytes((FICHA + "nota: collaboration\n").encode("ascii"))
    unreadable = destino / ".agent" / "runtime" / "flight" / "vuelo-a" / "diseno"
    _borrador_266e(destino, "tr850", vuelo="vuelo-a", texto=FICHA + "vuelo-a\n")
    otra = _borrador_266e(
        destino, "tr851", vuelo="vuelo-b", texto=FICHA + "nota: vuelo-b\n"
    )
    original_is_dir = Path.is_dir

    def fake_is_dir(path: Path, *args: object, **kwargs: object) -> bool:
        if path.resolve() == unreadable.resolve():
            raise PermissionError("vuelo-a sin permiso")
        return original_is_dir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 1
    assert _colisiones_266e(salida) == [
        str(collaboration.resolve()),
        str(otra.resolve()),
    ]
    assert len(avisos) == 1
    assert "vuelo-a" in avisos[0]


@pytest.mark.parametrize("superficie", ("cola", "archivo"), ids=("cola", "archivo"))
def test_266e_d10_superficie_ilegible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    superficie: str,
) -> None:
    """d-10: una superficie no legible avisa y evita el censo de diseno."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    surface = (
        destino / ".agent" / "collaboration" / "backlog.md"
        if superficie == "cola"
        else destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    )
    surface.unlink()
    surface.mkdir()
    evaluada = _borrador_266e(destino, "tr849")
    _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n")

    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 0
    assert _colisiones_266e(salida) == []
    assert len(avisos) == 1
    assert str(surface) in avisos[0]


def test_266e_d10_cola_no_utf8_con_fila_en_el_archivo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-10: una cola no UTF-8 avisa aunque el archivo contenga la fila."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_bytes(b"\xff\xfe\x80")
    archive = destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    with archive.open("ab") as stream:
        stream.write(f"| Alta | {TICKET_266E} | alta |\n".encode("ascii"))
    evaluada = _borrador_266e(destino, "tr849")
    _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n")

    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 0
    assert _colisiones_266e(salida) == []
    assert len(avisos) == 1
    assert str(backlog) in avisos[0]


def test_266e_d10_cola_con_fila_y_archivo_ilegible_avisa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-10: una fila en cola y un archivo ilegible producen un aviso."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    with backlog.open("ab") as stream:
        stream.write(f"| Alta | {TICKET_266E} | alta |\n".encode("ascii"))
    archive = destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    archive.write_bytes(b"\xff\xfe\x80")
    evaluada = _borrador_266e(destino, "tr849")
    _borrador_266e(destino, "tr850", texto=FICHA + "nota: otra\n")

    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 0
    assert _colisiones_266e(salida) == []
    assert len(avisos) == 1
    assert str(archive) in avisos[0]


def test_266e_d10_sin_destino_un_solo_aviso(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-10: sin AGENT_PROJECT_ROOT se conserva un unico aviso."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = _repo_266e(tmp_path)
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{TICKET_266E}.md"

    rc, salida = _check_266e(repo, ficha, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 0
    assert len(avisos) == 1
    assert "AGENT_PROJECT_ROOT" in avisos[0]


def test_266e_d11_candidata_ilegible_choca(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-11: una candidata no UTF-8 cuenta como colision y avisa."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849")
    candidata = _borrador_266e(destino, "tr850")
    candidata.write_bytes(FICHA.encode("ascii") + b"\xff\n")

    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 1
    assert _colisiones_266e(salida) == [str(candidata.resolve())]
    assert len(avisos) == 1
    assert str(candidata) in avisos[0]


def test_266e_d11_ilegible_junto_a_copia_identica_choca(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """d-11: una ilegible junto a una copia identica provoca colision."""
    repo = _repo_266e(tmp_path)
    destino = _destino_266e(tmp_path, monkeypatch)
    evaluada = _borrador_266e(destino, "tr849")
    copia = _borrador_266e(destino, "tr850")
    ilegible = _borrador_266e(
        destino,
        "tr850",
        nombre=f"FICHA_{TICKET_266E}_r1.md",
    )
    ilegible.write_bytes(FICHA.encode("ascii") + b"\xff\n")

    rc, salida = _check_266e(repo, evaluada, capsys)
    avisos = [line for line in salida.splitlines() if line.startswith("AVISO:")]

    assert rc == 1
    assert _colisiones_266e(salida) == [str(sorted((copia, ilegible))[0].resolve())]
    assert len(avisos) == 1
    assert str(ilegible) in avisos[0]
