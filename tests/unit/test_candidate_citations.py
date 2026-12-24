"""Pruebas unitarias de la comprobacion de citas del candidato."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts import check_backlog_admission as cba
from scripts.flight import candidate_citations as cc


def _git(repo: Path, *args: str) -> str:
    """Before: ``repo`` es una carpeta de fixture.

    During: ejecuta Git con salida capturada y fallo explicito.
    After: devuelve stdout sin espacios finales.
    """
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, message: str, *paths: str) -> str:
    """Before: ``paths`` son cambios ya escritos dentro de ``repo``.

    During: anade todas las rutas indicadas y crea un commit fixture.
    After: devuelve el SHA completo del commit.
    """
    _git(repo, "add", "--", *paths)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _init_repo(path: Path) -> Path:
    """Before: ``path`` no existe como repositorio.

    During: crea Git con identidad local y un README inicial.
    After: devuelve la raiz inicializada.
    """
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@e.com")
    _git(path, "config", "user.name", "T")
    (path / "README.md").write_text("fixture\n", encoding="utf-8")
    _commit(path, "init", "README.md")
    return path


def _source() -> str:
    """Before: los recibos necesitan una fuente estable.

    During: construye ocho lineas con el ancla al final.
    After: devuelve el contenido ASCII de la fuente.
    """
    return "a1\na2\na3\na4\na5\na6\na7\ndef ancla():\n    return 1\n"


def _ficha(ticket: str, line: int = 8) -> str:
    """Before: ``ticket`` identifica el alta de un fixture.

    During: forma una ficha con disparador y recibo valido.
    After: devuelve la ficha que el guard de admision puede medir.
    """
    return (
        "delivery_authority: repo_motor\n"
        "autor_modelo: codex|gpt-5.6-luna\n"
        "revisor_modelo: claude|sonnet\n"
        "DECISION DE PROCESO: prueba\n"
        "PRIMARY_SOURCE_CHECK:\n"
        f"  candidato_id: {ticket}\n"
        "  estado: TIPIFICADA-FORMA\n"
        "  universo: {herramienta: 1}\n"
        "  conteo_total: 1\n"
        "  comando: 'git grep'\n"
        "  cwd: '.'\n"
        "  root: 'repo_motor'\n"
        "  fecha: '2026-12-24'\n"
        "  rc: 0\n"
        f"  citas: [{{ruta: herramienta/citada.py, linea: {line}, texto: 'def ancla():'}}]\n"
    )


def _destination(
    tmp_path: Path, *, git: bool = True, registry: str | None = None
) -> Path:
    """Before: se necesita un destino minimo con backlog y ficha.

    During: crea los artefactos, inicializa Git y publica origin/main cuando se pide.
    After: devuelve la carpeta destino.
    """
    destination = tmp_path / "destino"
    (destination / ".agent" / "collaboration").mkdir(parents=True)
    (destination / ".agent" / "collaboration" / "backlog.md").write_text(
        "| Media | WOT-2026-999z | fixture |\n", encoding="utf-8"
    )
    (destination / ".agent" / "collaboration" / "FICHA_WOT-2026-999z.md").write_text(
        _ficha("WOT-2026-999z"), encoding="utf-8"
    )
    if registry is not None:
        (destination / ".agent" / "config").mkdir(parents=True)
        (destination / ".agent" / "config" / "producer_registry.yaml").write_text(
            registry, encoding="utf-8"
        )
    if git:
        _init_repo(destination)
        _git(destination, "add", "-A")
        _git(destination, "commit", "-q", "-m", "destino")
        _git(destination, "update-ref", "refs/remotes/origin/main", "HEAD")
    return destination


def _motor(tmp_path: Path, registry: str = "productores: []\n") -> Path:
    """Before: se necesita un motor con una fuente y un inventario.

    During: crea ambos artefactos en el commit inicial del motor.
    After: devuelve la raiz del motor.
    """
    motor = _init_repo(tmp_path / "motor")
    (motor / "herramienta").mkdir()
    (motor / "herramienta" / "citada.py").write_text(_source(), encoding="utf-8")
    (motor / ".agent" / "config").mkdir(parents=True)
    (motor / ".agent" / "config" / "producer_registry.yaml").write_text(
        registry, encoding="utf-8"
    )
    _commit(
        motor,
        "motor base",
        "herramienta/citada.py",
        ".agent/config/producer_registry.yaml",
    )
    return motor


def _alta(destino: Path, monkeypatch, ticket: str = "WOT-2026-998a") -> str:
    """Before: ``destino`` tiene un HEAD base con la fila de alta.

    During: fija el corte y commitea backlog y ficha juntos.
    After: devuelve el SHA de alta.
    """
    monkeypatch.setattr(
        cba, "PRIMARY_SOURCE_CUTOFF_SHA", _git(destino, "rev-parse", "HEAD")
    )
    ficha = destino / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    if not ficha.exists():
        ficha.write_text(_ficha(ticket), encoding="utf-8")
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + f"| Media | {ticket} | extra |\n",
        encoding="utf-8",
    )
    return _commit(
        destino, f"alta {ticket}", ".agent/collaboration/backlog.md", str(ficha)
    )


@pytest.mark.parametrize(
    "case",
    [
        "sin-git",
        "anidado",
        "sin-origin",
        "git-log",
        "git-ficha",
        "inventario-ilegible-head",
        "productores-no-lista-head",
        "entrada-no-objeto-head",
        "inventario-ilegible-resultante",
        "productores-no-lista-resultante",
        "entrada-no-objeto-resultante",
    ],
    ids=[
        "sin-git",
        "anidado",
        "sin-origin",
        "git-log",
        "git-ficha",
        "inventario-ilegible-head",
        "productores-no-lista-head",
        "entrada-no-objeto-head",
        "inventario-ilegible-resultante",
        "productores-no-lista-resultante",
        "entrada-no-objeto-resultante",
    ],
)
def test_231v_v09_not_verifiable_causes(tmp_path, monkeypatch, case):  # noqa: C901
    """Before: cada variante elimina una evidencia necesaria.

    During: se ejecuta la superficie afectada del modulo.
    After: el resultado es NotVerifiable o rc 2 con causa nombrada.
    """
    if case == "sin-git":
        destination = _destination(tmp_path, git=False)
        with pytest.raises(cc.NotVerifiable, match="no es un repositorio git"):
            cc.scan_altas(destination)
        return
    if case == "anidado":
        parent = _init_repo(tmp_path / "parent")
        destination = parent / "destino"
        (destination / ".agent" / "collaboration").mkdir(parents=True)
        with pytest.raises(cc.NotVerifiable, match="no es un repositorio git"):
            cc.scan_altas(destination)
        return
    destination = _destination(tmp_path)
    if case == "sin-origin":
        _git(destination, "update-ref", "-d", "refs/remotes/origin/main")
        with pytest.raises(cc.NotVerifiable, match="origin/main"):
            cc.scan_altas(destination)
        return
    if case == "git-log":
        original = cba.git

        def fail_log(repo, *args):
            if "log" in args:
                raise cba.MeasurementError("log roto")
            return original(repo, *args)

        monkeypatch.setattr(cba, "git", fail_log)
        with pytest.raises(cc.NotVerifiable, match="git fallo al leer las altas"):
            cc.scan_altas(destination)
        return
    if case == "git-ficha":
        _alta(destination, monkeypatch)
        original_batch = cba._git_batch
        calls = 0

        def fail_ficha(repo, args, stdin):
            nonlocal calls
            calls += 1
            if calls > 2:
                raise cba.MeasurementError("ficha rota")
            return original_batch(repo, args, stdin)

        monkeypatch.setattr(cba, "_git_batch", fail_ficha)
        with pytest.raises(cc.NotVerifiable, match="git fallo al leer las altas"):
            cc.scan_altas(destination)
        return
    bad_values = {
        "inventario-ilegible-head": "[",
        "productores-no-lista-head": "productores: {}\n",
        "entrada-no-objeto-head": "productores: [1]\n",
    }
    if case in bad_values:
        bad_motor = _motor(tmp_path / "malo", bad_values[case])
        with pytest.raises(cc.NotVerifiable, match=r"inventario|productores|entrada"):
            cc.prepare(destination, bad_motor, "HEAD")
        return
    motor = _motor(tmp_path)
    plan = cc.Plan(destination, (), True)
    result_tree = tmp_path / "result"
    (result_tree / ".agent" / "config").mkdir(parents=True)
    result_values = {
        "inventario-ilegible-resultante": "[",
        "productores-no-lista-resultante": "productores: {}\n",
        "entrada-no-objeto-resultante": "productores: [1]\n",
    }
    (result_tree / ".agent" / "config" / "producer_registry.yaml").write_text(
        result_values[case], encoding="utf-8"
    )
    rc, lines = cc.judge(plan, motor, result_tree)
    assert rc == 2
    assert lines[0].startswith("NO VERIFICABLE citas: ")


def test_231v_v09_missing_ficha_is_not_judged(tmp_path, monkeypatch):
    """Before: una fila nueva no tiene ficha en su commit de alta.

    During: se escanea el rango con el corte fijado antes de la fila.
    After: el alta queda fuera sin excepcion.
    """
    destination = _destination(tmp_path)
    cutoff = _git(destination, "rev-parse", "HEAD")
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    backlog = destination / ".agent" / "collaboration" / "backlog.md"
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + "| Media | WOT-2026-998b | sin ficha |\n",
        encoding="utf-8",
    )
    _commit(destination, "fila sin ficha", ".agent/collaboration/backlog.md")
    assert cc.scan_altas(destination) == []


def test_231v_v10_same_altas_as_the_push(tmp_path, monkeypatch):
    """Before: el destino contiene el historial completo que juzga el push.

    During: crea altas antes y despues del corte, movimientos entre superficies,
        una rama fusionada y un ID invalido, usando commits independientes.
    After: scan_altas coincide con el oraculo de admision y solo C es exenta.
    """
    destination = _destination(tmp_path)
    backlog = destination / ".agent" / "collaboration" / "backlog.md"
    archive = destination / ".agent" / "collaboration" / "_archive" / "backlog_done.md"

    def add_alta(ticket: str, message: str) -> str:
        ficha = destination / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
        ficha.write_text(_ficha(ticket), encoding="utf-8")
        backlog.write_text(
            backlog.read_text(encoding="utf-8") + f"| Media | {ticket} | {message} |\n",
            encoding="utf-8",
        )
        return _commit(
            destination,
            message,
            ".agent/collaboration/backlog.md",
            str(ficha),
        )

    add_alta("WOT-2026-998p", "alta anterior al corte")
    (destination / "README.md").write_text("corte\n", encoding="utf-8")
    cutoff_commit = _commit(destination, "corte", "README.md")
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff_commit)
    commit_a = add_alta("WOT-2026-998a", "alta A")
    commit_b1 = add_alta("WOT-2026-998b", "alta B")
    commit_c = add_alta("WOT-2026-998c", "alta C")
    monkeypatch.setattr(
        cba, "PRIMARY_SOURCE_RETROACTIVE_EXEMPT", frozenset({"WOT-2026-998c"})
    )
    monkeypatch.setattr(
        cba,
        "PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS",
        {"WOT-2026-998c": (commit_c[:12],)},
    )

    ficha_d = destination / ".agent" / "collaboration" / "FICHA_WOT-2026-998d.md"
    ficha_d.write_text("autor_modelo: codex|gpt-5.6-luna\n", encoding="utf-8")
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + "| Media | WOT-2026-998d | alta D |\n",
        encoding="utf-8",
    )
    _commit(destination, "alta D", ".agent/collaboration/backlog.md", str(ficha_d))

    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text("| Media | WOT-2026-998a | alta A |\n", encoding="utf-8")
    backlog.write_text(
        "\n".join(
            line
            for line in backlog.read_text(encoding="utf-8").splitlines()
            if "WOT-2026-998a" not in line
        )
        + "\n",
        encoding="utf-8",
    )
    _commit(
        destination,
        "archiva A",
        ".agent/collaboration/backlog.md",
        ".agent/collaboration/_archive/backlog_done.md",
    )

    backlog.write_text(
        "\n".join(
            line
            for line in backlog.read_text(encoding="utf-8").splitlines()
            if "WOT-2026-998b" not in line
        )
        + "\n",
        encoding="utf-8",
    )
    _commit(destination, "sale B", ".agent/collaboration/backlog.md")
    commit_b2 = add_alta("WOT-2026-998b", "vuelve B")

    main_ref = _git(destination, "branch", "--show-current")
    _git(destination, "checkout", "-q", "-b", "rama-e")
    commit_e = add_alta("WOT-2026-998e", "alta E")
    _git(destination, "checkout", "-q", main_ref)
    (destination / "README.md").write_text("intermedio\n", encoding="utf-8")
    _commit(destination, "cambio paralelo", "README.md")
    _git(destination, "merge", "--no-ff", "-q", "rama-e", "-m", "fusion E")

    ficha_z = destination / ".agent" / "collaboration" / "FICHA_WOT-2026-998zz.md"
    ficha_z.write_text(_ficha("WOT-2026-998zz"), encoding="utf-8")
    backlog.write_text(
        backlog.read_text(encoding="utf-8")
        + "| Media | WOT-2026-998zz | doble letra |\n",
        encoding="utf-8",
    )
    _commit(
        destination,
        "alta doble letra",
        ".agent/collaboration/backlog.md",
        str(ficha_z),
    )

    altas_push: list[dict] = []
    surfaces = [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES]
    for sha in _git(
        destination, "log", "--reverse", "--format=%H", "origin/main..HEAD"
    ).splitlines():
        cba._audit_commit(destination, sha, surfaces, {}, altas_push, [], [])
    oraculo = {
        (alta["id"], alta["commit"])
        for alta in altas_push
        if cba._primary_source_finding(destination, alta, []) is not None
    }
    observed = cc.scan_altas(destination)
    assert {(alta.ticket, alta.commit) for alta in observed} == oraculo
    assert oraculo == {
        ("WOT-2026-998a", commit_a),
        ("WOT-2026-998b", commit_b1),
        ("WOT-2026-998b", commit_b2),
        ("WOT-2026-998c", commit_c),
        ("WOT-2026-998e", commit_e),
    }
    assert [alta.ticket for alta in observed if alta.exempt] == ["WOT-2026-998c"]


def test_231v_new_inventory_key_that_fails_is_a_break(tmp_path):
    """Before: HEAD tiene inventario vacio.

    During: el arbol resultante introduce una cita sin ancla.
    After: judge bloquea la nueva clave.
    """
    destination = _destination(tmp_path, registry="productores: []\n")
    motor = _motor(tmp_path)
    result = tmp_path / "result"
    (result / ".agent" / "config").mkdir(parents=True)
    (result / ".agent" / "config" / "producer_registry.yaml").write_text(
        "productores:\n  - script_linea: 'herramienta/citada.py:8'\n    script_contiene: 'no existe'\n",
        encoding="utf-8",
    )
    rc, lines = cc.judge(cc.Plan(destination, (), True), motor, result)
    assert rc == 1
    assert any(line.startswith("  PRODUCTOR ") for line in lines)


def test_231v_rotation_citation_is_its_own_key(tmp_path):
    """Before: script y rotacion son dos citas del mismo productor.

    During: solo la herramienta de rotacion pierde su ancla.
    After: el bloqueo nombra la rama rotacion del inventario.
    """
    destination = _destination(tmp_path, registry="productores: []\n")
    good_registry = (
        "productores:\n"
        "  - script_linea: 'herramienta/citada.py:8'\n"
        "    script_contiene: 'def ancla'\n"
        "    rotacion:\n"
        "      herramienta_linea: 'herramienta/citada.py:8'\n"
        "      herramienta_contiene: 'def ancla'\n"
    )
    bad_registry = (
        "productores:\n"
        "  - script_linea: 'herramienta/citada.py:8'\n"
        "    script_contiene: 'def ancla'\n"
        "    rotacion:\n"
        "      herramienta_linea: 'herramienta/citada.py:8'\n"
        "      herramienta_contiene: 'no existe'\n"
    )
    motor = _motor(tmp_path, good_registry)
    result = tmp_path / "result"
    (result / ".agent" / "config").mkdir(parents=True)
    (result / ".agent" / "config" / "producer_registry.yaml").write_text(
        bad_registry, encoding="utf-8"
    )
    rc, lines = cc.judge(cc.Plan(destination, (), True), motor, result)
    assert rc == 1
    assert any(".rotacion" in line for line in lines)
