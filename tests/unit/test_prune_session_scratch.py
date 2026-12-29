"""Barreras de `scripts/prune_session_scratch.py` (poda del scratch del harness).

El script BORRA de forma irreversible, asi que sus tres propiedades de seguridad
se prueban aqui y cada una tiene su mutacion:

1. `--dry-run` es el DEFECTO: sin `--apply` no desaparece nada.
2. Una sesion tocada dentro de la ventana NO se poda -- es lo que protege a la
   sesion VIVA que ejecuta el cierre, sin tener que conocer su id.
3. Frontera dura: nada fuera de `<root>` se borra jamas.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import scripts.prune_session_scratch as prune
from scripts.prune_session_scratch import (
    _guard_inside_root,
    is_stale,
    main,
    session_dirs,
)


def _mk_session(root: Path, project: str, sid: str, *, age_days: float) -> Path:
    """Crea `<root>/<project>/<sid>/scratchpad` y le pone una edad concreta."""
    sess = root / project / sid
    (sess / "scratchpad").mkdir(parents=True)
    (sess / "scratchpad" / "f.txt").write_text("x", encoding="utf-8")
    old = time.time() - age_days * 86400
    for p in (sess / "scratchpad" / "f.txt", sess / "scratchpad", sess):
        os.utime(p, (old, old))
    return sess


def test_dry_run_is_the_default_and_deletes_nothing(tmp_path, capsys):
    """BARRERA 1: sin `--apply` no se borra nada, por viejo que sea."""
    root = tmp_path / "claude"
    sess = _mk_session(root, "proj", "vieja", age_days=90)

    rc = main(["--root", str(root), "--days", "14"])
    out = capsys.readouterr().out

    assert rc == 0
    assert sess.is_dir(), "el dry-run NO puede borrar: la sesion debe seguir ahi"
    assert "DRY-RUN" in out, out
    assert "candidatas(>14d)=1" in out, out


def test_apply_removes_only_the_stale_ones(tmp_path, capsys):
    """BARRERA 2: `--apply` borra la vieja y CONSERVA la reciente.

    Este es el control que protege a la sesion viva del cierre: no se la excluye
    por id, se la excluye por mtime.
    """
    root = tmp_path / "claude"
    vieja = _mk_session(root, "proj", "vieja", age_days=90)
    viva = _mk_session(root, "proj", "viva", age_days=0)

    rc = main(["--root", str(root), "--days", "14", "--apply"])
    out = capsys.readouterr().out

    assert rc == 0
    assert not vieja.exists(), "la sesion vieja debia podarse"
    assert viva.is_dir(), "la sesion RECIENTE no puede podarse jamas"
    assert "borradas=1" in out, out


def test_recent_child_keeps_the_session_alive(tmp_path):
    """BARRERA 2.bis: un hijo tocado AHORA salva un directorio padre viejo.

    Sin mirar los hijos, una sesion viva cuyo directorio raiz conserva mtime
    antiguo se auto-podaria mientras la escribe su propio cierre.
    """
    root = tmp_path / "claude"
    sess = _mk_session(root, "proj", "padre-viejo", age_days=90)
    # El hijo se toca AHORA; el padre sigue con mtime de hace 90 dias.
    (sess / "scratchpad" / "reciente.txt").write_text("y", encoding="utf-8")

    assert is_stale(sess, time.time() - 14 * 86400) is False, (
        "un hijo reciente mantiene VIVA la sesion aunque el padre sea viejo"
    )


def test_path_outside_root_aborts(tmp_path):
    """BARRERA 3: la frontera dura no se negocia."""
    root = tmp_path / "claude"
    root.mkdir()
    with pytest.raises(SystemExit) as exc:
        _guard_inside_root(tmp_path / "otro-sitio", root)
    assert "FUERA" in str(exc.value)


def test_unreadable_session_is_kept_not_pruned(tmp_path, monkeypatch):
    """Un DESCONOCIDO no es basura: si no se puede leer el mtime, se CONSERVA."""
    root = tmp_path / "claude"
    sess = _mk_session(root, "proj", "ilegible", age_days=90)

    def _boom(self):
        raise OSError("permiso denegado (simulado)")

    monkeypatch.setattr(Path, "iterdir", _boom)
    assert is_stale(sess, time.time()) is False


def test_session_dirs_only_walks_depth_two(tmp_path):
    """Solo `<root>/<proyecto>/<uuid>`: ni mas arriba ni mas abajo."""
    root = tmp_path / "claude"
    _mk_session(root, "proj", "s1", age_days=1)
    (root / "proj" / "s1" / "scratchpad" / "hondo").mkdir(parents=True, exist_ok=True)
    (root / "suelto.txt").write_text("no soy un proyecto", encoding="utf-8")

    found = session_dirs(root)
    assert [p.name for p in found] == ["s1"], found


def test_missing_root_is_not_an_error(tmp_path, capsys):
    """No encontrar basura NO es un fallo: exit 0 y lo dice."""
    rc = main(["--root", str(tmp_path / "no-existe")])
    assert rc == 0
    assert "nada que podar" in capsys.readouterr().out


def test_days_zero_is_refused(tmp_path, capsys):
    """`--days 0` podaria lo vivo: se rechaza con rc=2, no se ejecuta."""
    root = tmp_path / "claude"
    _mk_session(root, "proj", "viva", age_days=0)
    rc = main(["--root", str(root), "--days", "0", "--apply"])
    assert rc == 2, "una ventana de 0 dias debe rechazarse ANTES de borrar"
    assert "debe ser >= 1" in capsys.readouterr().err


def test_non_empty_candidates_are_named_not_hidden(tmp_path, capsys):
    """El dry-run NOMBRA las candidatas con contenido; no las esconde en un agregado.

    Lo levanto el gate del bucle L990 y el censo le dio la razon: un conteo
    agregado (`candidatas=1502`) hacia INVISIBLE que 4 de ellas tenian ficheros,
    una de ellas un documento de trabajo real. Para un borrado irreversible, ver
    el agregado no basta: el operador tiene que ver QUE va a borrar.
    """
    root = tmp_path / "claude"
    vacia = _mk_session(root, "proj", "vacia", age_days=90)
    (vacia / "scratchpad" / "f.txt").unlink()

    con_datos = _mk_session(root, "proj", "con-datos", age_days=90)
    (con_datos / "scratchpad" / "importante.md").write_text("dato", encoding="utf-8")
    old = time.time() - 90 * 86400
    for p in con_datos.rglob("*"):
        os.utime(p, (old, old))
    os.utime(con_datos, (old, old))

    main(["--root", str(root), "--days", "14"])
    out = capsys.readouterr().out

    assert "NO estan vacias" in out, out
    assert "con-datos" in out, "la candidata con contenido debe NOMBRARSE: " + out
    assert "Revisalas ANTES de --apply" in out, out


def test_all_empty_says_so_explicitly(tmp_path, capsys):
    """Si todas estan vacias, se DICE: el silencio no distingue 'ninguna' de 'no mire'."""
    root = tmp_path / "claude"
    sess = _mk_session(root, "proj", "vacia", age_days=90)
    (sess / "scratchpad" / "f.txt").unlink()

    main(["--root", str(root), "--days", "14"])
    out = capsys.readouterr().out

    assert "todas las candidatas estan vacias" in out, out


_480N_DIAS = 3
_480N_AHORA = time.time()


@pytest.fixture(autouse=True)
def _480n_sin_valores_de_fabrica(monkeypatch, tmp_path):
    """Before: el test podria usar los valores reales de fabrica.
    During: bloquea la raiz real y da una casa de juguete vacia.
    After: ninguna prueba del fichero puede llegar a Temp o a la casa real.
    """
    casa = tmp_path / "casa_de_juguete"
    casa.mkdir()
    monkeypatch.setattr(
        prune,
        "default_root",
        lambda: (_ for _ in ()).throw(AssertionError("fabrica prohibida")),
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: casa))


def _480n_mundo(tmp_path):
    """Before: ``tmp_path`` es un temporal aislado.
    During: crea Temp, casa, vuelos, libro y una conversacion ajena reciente.
    After: devuelve los cinco caminos del mundo de juguete.
    """
    base = tmp_path / "m"
    mundo = SimpleNamespace(
        root=base / "tmp" / "claude",
        home=base / "casa",
        vuelos=base / "vuelos",
        libro=base / "libro.jsonl",
    )
    mundo.root.mkdir(parents=True)
    mundo.home.mkdir(parents=True)
    mundo.vuelos.mkdir(parents=True)
    _480n_registro(mundo, [])
    _480n_charla(mundo, "otra", 0, proyecto="C--otro")
    return mundo


def _480n_borrador(mundo, sid, dias=30, proyecto="proj"):
    """Before: ``mundo`` esta aislado y ``sid`` identifica una sesion.
    During: crea un fichero profundo y envejece todos sus contenedores.
    After: devuelve la carpeta de la sesion con la edad solicitada.
    """
    sesion = mundo.root / proyecto / sid
    fichero = sesion / "scratchpad" / "a" / "b" / "f.txt"
    fichero.parent.mkdir(parents=True)
    fichero.write_text("contenido", encoding="utf-8")
    viejo = time.time() - dias * 86400
    for path in (
        sesion,
        sesion / "scratchpad",
        sesion / "scratchpad" / "a",
        fichero.parent,
        fichero,
    ):
        os.utime(path, (viejo, viejo))
    return sesion


def _480n_charla(mundo, sid, dias, cuenta=".claude", proyecto="C--w-z1"):
    """Before: ``mundo`` contiene una casa de juguete.
    During: crea una copia de la conversacion bajo la cuenta indicada y fija su mtime.
    After: devuelve la ruta ``.jsonl`` que representa esa copia.
    """
    charla = mundo.home / cuenta / "projects" / proyecto / f"{sid}.jsonl"
    charla.parent.mkdir(parents=True, exist_ok=True)
    charla.write_text("{}\n", encoding="utf-8")
    viejo = time.time() - dias * 86400
    os.utime(charla, (viejo, viejo))
    return charla


def _480n_registro(mundo, filas):
    """Before: ``mundo`` tiene una raiz de vuelos de juguete.
    During: escribe un registro de sesiones con ``filas``.
    After: devuelve la ruta del registro escrito.
    """
    registro = mundo.vuelos / "v" / "session_registry.json"
    registro.parent.mkdir(parents=True, exist_ok=True)
    registro.write_text(json.dumps({"sessions": filas}), encoding="utf-8")
    return registro


def _480n_enlace(enlace, destino):
    """Before: ``destino`` es una carpeta del temporal y ``enlace`` no existe.
    During: crea una union de directorio en Windows o un enlace simbolico fuera de el.
    After: devuelve ``enlace`` y deja intacto el destino enlazado.
    """
    enlace.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        codigo = os.system(f'mklink /J "{enlace}" "{destino}" > nul')  # noqa: S605
        if codigo != 0:
            raise OSError(f"mklink fallo con rc {codigo}")
    else:
        os.symlink(destino, enlace, target_is_directory=True)
    return enlace


def _480n_lanza(mundo, *mas, vuelos=True):
    """Before: ``mundo`` solo contiene rutas bajo su carpeta ``m``.
    During: invoca ``prune.main`` con las rutas de juguete y captura SystemExit.
    After: devuelve el rc y la ultima fila del libro, o una fila vacia.
    """
    if mundo.root.parent.parent.name != "m" or mundo.home.parent.name != "m":
        raise AssertionError("_480n_lanza: rutas fuera del mundo")
    temp = Path(tempfile.gettempdir()).resolve()
    if mundo.root.resolve() in (temp, temp / "claude") or mundo.home.resolve() in (
        temp,
        temp / "claude",
    ):
        raise AssertionError("_480n_lanza: ruta de fabrica")
    if not mundo.root.is_relative_to(mundo.root.parent.parent):
        raise AssertionError("_480n_lanza: raiz no aislada")
    args = ["--root", str(mundo.root), "--home", str(mundo.home)]
    if vuelos:
        args += ["--flights-root", str(mundo.vuelos)]
    args += ["--libro", str(mundo.libro), *map(str, mas)]
    try:
        rc = prune.main(args)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    fila = {}
    if mundo.libro.is_file():
        lineas = mundo.libro.read_text(encoding="utf-8").splitlines()
        if lineas:
            fila = json.loads(lineas[-1])
    return rc, fila


def test_480n_n00_nada_cae_en_las_carpetas_de_verdad(tmp_path):
    """Before: la fixture ha puesto valores seguros de fabrica.
    During: comprueba la raiz por defecto y la casa de Path.home.
    After: la raiz real falla y la casa queda bajo el temporal del caso.
    """
    with pytest.raises(AssertionError):
        prune.default_root()
    casa = Path.home()
    assert casa == tmp_path / "casa_de_juguete", f"n-00: casa inesperada {casa!r}"


def test_480n_n01_lo_tocado_muy_adentro_se_conserva(tmp_path):
    """Before: hay dos borradores viejos y uno tiene un fichero profundo reciente.
    During: aplica la poda con el plazo de fabrica.
    After: conserva el tocado y elimina el totalmente viejo.
    """
    mundo = _480n_mundo(tmp_path)
    conserva = _480n_borrador(mundo, "s1")
    elimina = _480n_borrador(mundo, "s2")
    (conserva / "scratchpad" / "a" / "b" / "f.txt").write_text("hoy", encoding="utf-8")
    rc, fila = _480n_lanza(mundo, "--apply")
    assert conserva.is_dir(), f"n-01: sesion tocada desaparecio {conserva!r}"
    assert not elimina.exists(), f"n-01: sesion vieja sigue {elimina!r}"
    assert rc == 0, f"n-01: rc inesperado {rc!r}"
    assert fila.get("borradas") == 1, f"n-01: fila inesperada {fila!r}"


@pytest.mark.parametrize(
    "variante",
    ["principal", "otra_cuenta", "vieja"],
    ids=["principal", "otra_cuenta", "vieja"],
)
def test_480n_n02_con_la_conversacion_viva_no_se_toca(tmp_path, variante):
    """Before: el borrador es viejo y las copias de conversacion cambian segun el caso.
    During: ejecuta la poda sobre las dos cuentas o solo la copia vieja.
    After: una copia reciente conserva el borrador y la vieja aislada se elimina.
    """
    mundo = _480n_mundo(tmp_path)
    sesion = _480n_borrador(mundo, "s1")
    if variante == "principal":
        charla = _480n_charla(mundo, "s1", 0, cuenta=".claude")
        _480n_charla(mundo, "s1", 40, cuenta=".claude-otra")
        esperado = True
    elif variante == "otra_cuenta":
        charla = _480n_charla(mundo, "s1", 0, cuenta=".claude-otra")
        _480n_charla(mundo, "s1", 40, cuenta=".claude")
        esperado = True
    else:
        charla = _480n_charla(mundo, "s1", 40, cuenta=".claude")
        esperado = False
    rc, fila = _480n_lanza(mundo, "--apply")
    assert sesion.is_dir() is esperado, f"n-02 {variante}: sesion inesperada {sesion!r}"
    assert charla.is_file(), f"n-02 {variante}: conversacion desaparecio {charla!r}"
    assert rc == 0, f"n-02 {variante}: rc inesperado {rc!r}"
    assert fila.get("borradas") == (0 if esperado else 1), (
        f"n-02 {variante}: fila {fila!r}"
    )


@pytest.mark.parametrize(
    "variante",
    ["con_conversacion", "nombre_largo", "nombre_corto", "asentada"],
    ids=["con_conversacion", "nombre_largo", "nombre_corto", "asentada"],
)
def test_480n_n03_la_pausa_se_respeta(tmp_path, variante, capsys):
    """Before: una fila PAUSADA o ASENTADA y un borrador de cuarenta dias estan preparados.
    During: compara la ruta larga y la huella corta que usa Claude.
    After: las pausadas quedan, la asentada se elimina y se informa el emparejamiento.
    """
    mundo = _480n_mundo(tmp_path)
    largo = "D--casa--t3-worktrees-un-repo-Z9"
    worktree = "D:/casa/.t3/worktrees/un_repo/Z9/"
    proyecto = (
        "proj"
        if variante in ("con_conversacion", "asentada")
        else largo
        if variante == "nombre_largo"
        else "8ff9080402a1604d"
    )
    sesion = _480n_borrador(mundo, "s1", 40, proyecto=proyecto)
    _480n_registro(
        mundo,
        [
            {
                "status": "ASENTADA" if variante == "asentada" else "pausada (x)",
                "worktree": worktree,
            }
        ],
    )
    if variante in ("con_conversacion", "asentada"):
        _480n_charla(mundo, "s1", 40, proyecto=largo)
    rc, fila = _480n_lanza(mundo, "--apply")
    queda = variante != "asentada"
    assert sesion.is_dir() is queda, f"n-03 {variante}: sesion inesperada {sesion!r}"
    assert rc == 0, f"n-03 {variante}: rc inesperado {rc!r}"
    assert fila.get("borradas") == (0 if queda else 1), (
        f"n-03 {variante}: fila {fila!r}"
    )
    assert fila.get("aplicado") is True, (
        f"n-03 {variante}: aplicado inesperado {fila!r}"
    )
    if variante == "con_conversacion":
        salida = capsys.readouterr().out
        assert "arboles en pausa=1 con conversaciones=1" in salida, (
            f"n-03 {variante}: salida {salida!r}"
        )


@pytest.mark.parametrize(
    "variante",
    [
        "json_roto",
        "sin_lista",
        "sin_registros",
        "pausada_sin_carpeta",
        "pausada_vacia",
        "sin_conversaciones",
        "cuenta_ilegible",
        "sin_vuelos",
    ],
    ids=[
        "json_roto",
        "sin_lista",
        "sin_registros",
        "pausada_sin_carpeta",
        "pausada_vacia",
        "sin_conversaciones",
        "cuenta_ilegible",
        "sin_vuelos",
    ],
)
def test_480n_n04_si_no_se_entiende_no_borra(tmp_path, variante, monkeypatch):
    """Before: hay un borrador viejo y una forma concreta de datos ilegibles.
    During: intenta aplicar la poda con el libro de auditoria.
    After: no borra, registra rc 1, o rechaza rc 2 si falta flights-root.
    """
    mundo = _480n_mundo(tmp_path)
    sesion = _480n_borrador(mundo, "s1")
    if variante == "json_roto":
        _480n_registro(mundo, []).write_text("{roto", encoding="utf-8")
    elif variante == "sin_lista":
        _480n_registro(mundo, {})
    elif variante == "sin_registros":
        (mundo.vuelos / "v" / "session_registry.json").unlink()
    elif variante == "pausada_sin_carpeta":
        _480n_registro(mundo, [{"status": "PAUSADA", "worktree": None}])
    elif variante == "pausada_vacia":
        _480n_registro(mundo, [{"status": "PAUSADA", "worktree": " "}])
    elif variante == "sin_conversaciones":
        mundo.home = mundo.home.parent / "casa_vacia"
        mundo.home.mkdir()
    elif variante == "cuenta_ilegible":
        proyecto = mundo.home / ".claude-otra" / "projects" / "C--ilegible"
        _480n_charla(mundo, "otra2", 40, cuenta=".claude-otra", proyecto="C--ilegible")
        real = Path.iterdir
        monkeypatch.setattr(
            Path,
            "iterdir",
            lambda self: (
                (_ for _ in ()).throw(PermissionError("ilegible"))
                if self == proyecto
                else real(self)
            ),
        )
    else:
        rc, fila = _480n_lanza(mundo, "--apply", vuelos=False)
        assert sesion.is_dir(), f"n-04 sin_vuelos: el borrador desaparecio {sesion!r}"
        assert rc == 2, f"n-04 sin_vuelos: rc inesperado {rc!r}"
        assert fila == {}, f"n-04 sin_vuelos: libro inesperado {fila!r}"
        assert not mundo.libro.exists(), (
            f"n-04 sin_vuelos: libro creado {mundo.libro!r}"
        )
        return
    rc, fila = _480n_lanza(mundo, "--apply")
    assert sesion.is_dir(), f"n-04 {variante}: se borro ante datos ilegibles {sesion!r}"
    assert rc == 1, f"n-04 {variante}: rc inesperado {rc!r}"
    assert fila.get("rc") == 1, f"n-04 {variante}: fila inesperada {fila!r}"
    assert fila.get("aplicado") is True, (
        f"n-04 {variante}: aplicado inesperado {fila!r}"
    )
    assert fila.get("borradas") == 0, f"n-04 {variante}: borro {fila!r}"


@pytest.mark.parametrize(
    "variante", ["solo_lectura", "enlace_dentro"], ids=["solo_lectura", "enlace_dentro"]
)
def test_480n_n05_borra_entero_y_no_sigue_enlaces(tmp_path, variante, monkeypatch):
    """Before: el candidato viejo contiene solo lectura o un enlace a datos externos.
    During: borra con el callback de reintento y sin seguir enlaces.
    After: desaparece el candidato y el destino enlazado queda intacto.
    """
    mundo = _480n_mundo(tmp_path)
    sesion = _480n_borrador(mundo, "s1")
    fuera = tmp_path / "fuera"
    if variante == "solo_lectura":
        os.chmod(sesion / "scratchpad" / "a" / "b" / "f.txt", stat.S_IREAD)
    else:
        fuera.mkdir()
        (fuera / "fuera.txt").write_text("intacto", encoding="utf-8")
        _480n_enlace(sesion / "scratchpad" / "en", fuera)
        ahora = time.time() + 30 * 86400
        monkey = SimpleNamespace(time=lambda: ahora)
        monkeypatch.setattr(prune, "time", monkey)
        os.utime(fuera / "fuera.txt", (ahora, ahora))
    rc, fila = _480n_lanza(mundo, "--apply")
    assert not sesion.exists(), f"n-05 {variante}: candidato sigue {sesion!r}"
    if variante == "enlace_dentro":
        contenido = (fuera / "fuera.txt").read_text(encoding="utf-8")
        assert contenido == "intacto", (
            f"n-05 {variante}: destino alterado {contenido!r}"
        )
    assert rc == 0, f"n-05 {variante}: rc inesperado {rc!r}"
    assert (fila.get("borradas"), fila.get("fallidas")) == (1, 0), (
        f"n-05 {variante}: fila {fila!r}"
    )


@pytest.mark.parametrize("variante", ["sesion", "proyecto"], ids=["sesion", "proyecto"])
def test_480n_n05e_un_enlace_no_es_una_sesion(tmp_path, variante):
    """Before: un proyecto o una sesion enlazados conviven con un candidato normal.
    During: ejecuta la poda sobre la raiz de juguete.
    After: conserva el enlace y su contenido, y elimina solo el candidato normal.
    """
    mundo = _480n_mundo(tmp_path)
    fuera = tmp_path / "fuera"
    fuera.mkdir()
    if variante == "sesion":
        enlace = mundo.root / "proj" / "enlace"
        _480n_enlace(enlace, fuera)
        (fuera / "f.txt").write_text("fuera", encoding="utf-8")
    else:
        (fuera / "s1").mkdir()
        (fuera / "s1" / "f.txt").write_text("fuera", encoding="utf-8")
        enlace = mundo.root / "enlace"
        _480n_enlace(enlace, fuera)
    viejo = time.time() - 30 * 86400
    for path in sorted(
        fuera.rglob("*"), key=lambda item: len(item.parts), reverse=True
    ):
        os.utime(path, (viejo, viejo))
    os.utime(fuera, (viejo, viejo))
    normal = _480n_borrador(mundo, "normal")
    rc, fila = _480n_lanza(mundo, "--apply")
    assert not normal.exists(), f"n-05e {variante}: normal sigue {normal!r}"
    assert fuera.exists(), f"n-05e {variante}: fuera desaparecio {fuera!r}"
    assert os.path.lexists(enlace), f"n-05e {variante}: enlace desaparecio {enlace!r}"
    externo = fuera / "f.txt" if variante == "sesion" else fuera / "s1" / "f.txt"
    texto = externo.read_text(encoding="utf-8")
    assert texto == "fuera", f"n-05e {variante}: texto externo alterado {texto!r}"
    assert rc == 0, f"n-05e {variante}: rc inesperado {rc!r}"
    assert fila.get("borradas") == 1, f"n-05e {variante}: fila inesperada {fila!r}"


def test_480n_n05s_las_skills_no_son_borradores(tmp_path):
    """Before: bundled-skills parece un proyecto viejo con contenido.
    During: aplica la poda diaria.
    After: la carpeta reservada y su contenido permanecen intactos.
    """
    mundo = _480n_mundo(tmp_path)
    sesion = _480n_borrador(mundo, "s1", proyecto="bundled-skills")
    rc, fila = _480n_lanza(mundo, "--apply")
    assert sesion.is_dir(), f"n-05s: skills desaparecieron {sesion!r}"
    assert rc == 0, f"n-05s: rc inesperado {rc!r}"
    assert fila.get("borradas") == 0, f"n-05s: fila inesperada {fila!r}"


@pytest.mark.parametrize(
    "variante",
    ["tocada", "en_pausa", "conversacion_nueva", "registro_roto"],
    ids=["tocada", "en_pausa", "conversacion_nueva", "registro_roto"],
)
def test_480n_n06_se_mira_otra_vez_antes_de_borrar(tmp_path, variante, monkeypatch):
    """Before: dos candidatos viejos estan ordenados para borrar s1 primero.
    During: al borrar s1 cambia el dato que protege s2 y avanza el reloj cuando toca.
    After: s1 desaparece, s2 queda y el registro refleja si la relectura fallo.
    """
    mundo = _480n_mundo(tmp_path)
    s1 = _480n_borrador(mundo, "s1", proyecto="A--w-z7")
    s2 = _480n_borrador(mundo, "s2", proyecto="C--w-z8")
    original = prune.shutil.rmtree
    reloj = [_480N_AHORA]
    if variante != "tocada":
        monkeypatch.setattr(prune, "time", SimpleNamespace(time=lambda: reloj[0]))

    def rmtree_envuelto(path, *args, **kwargs):
        """Before: ``path`` es la primera sesion candidata.
        During: cambia el dato que protege a la segunda antes del borrado real.
        After: delega en ``rmtree`` y conserva la segunda cuando corresponde.
        """
        if Path(path) == s1:
            if variante == "tocada":
                f = s2 / "scratchpad" / "a" / "b" / "f.txt"
                f.write_text("tocado", encoding="utf-8")
                viejo = reloj[0] - 30 * 86400
                for p in (s2, s2 / "scratchpad", s2 / "scratchpad" / "a", f.parent):
                    os.utime(p, (viejo, viejo))
            else:
                reloj[0] += 61
                if variante == "en_pausa":
                    _480n_registro(
                        mundo, [{"status": "PAUSADA", "worktree": "C:/w/z8"}]
                    )
                elif variante == "conversacion_nueva":
                    _480n_charla(
                        mundo, "s2", 0, cuenta=".claude-otra", proyecto="C--w-z8"
                    )
                else:
                    _480n_registro(mundo, []).write_text("{roto", encoding="utf-8")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(prune.shutil, "rmtree", rmtree_envuelto)
    rc, fila = _480n_lanza(mundo, "--apply")
    assert not s1.exists(), f"n-06 {variante}: primera sigue {s1!r}"
    assert s2.is_dir(), f"n-06 {variante}: segunda desaparecio {s2!r}"
    assert rc == (1 if variante == "registro_roto" else 0), (
        f"n-06 {variante}: rc {rc!r}"
    )
    assert fila.get("rc") == (1 if variante == "registro_roto" else 0), (
        f"n-06 {variante}: fila rc {fila!r}"
    )
    assert fila.get("borradas") == 1, f"n-06 {variante}: fila inesperada {fila!r}"


@pytest.mark.parametrize(
    "variante",
    ["en_seco", "un_dia_menos", "un_dia_mas"],
    ids=["en_seco", "un_dia_menos", "un_dia_mas"],
)
def test_480n_n07_los_dias_y_el_modo(tmp_path, variante):
    """Before: un borrador tiene una edad controlada alrededor del plazo.
    During: prueba el modo en seco y los dos limites de dias.
    After: solo el caso por encima del plazo se elimina y aplicado queda correcto.
    """
    mundo = _480n_mundo(tmp_path)
    dias = (
        30
        if variante == "en_seco"
        else _480N_DIAS - 1
        if variante == "un_dia_menos"
        else _480N_DIAS + 1
    )
    sesion = _480n_borrador(mundo, "s1", dias=dias)
    args = [] if variante == "en_seco" else ["--apply"]
    rc, fila = _480n_lanza(mundo, *args)
    queda = variante != "un_dia_mas"
    assert sesion.is_dir() is queda, f"n-07 {variante}: estado inesperado {sesion!r}"
    assert rc == 0, f"n-07 {variante}: rc inesperado {rc!r}"
    assert fila.get("aplicado") is (variante != "en_seco"), (
        f"n-07 {variante}: aplicado {fila!r}"
    )


def test_480o_o02_el_documento_dice_los_mismos_dias():
    """Before: el programa y el documento de rotacion llevan cada uno su plazo.
    During: lee los dos sitios de m-10 donde el documento da los dias.
    After: ambos dicen el plazo del programa, que es el que fijo el usuario.
    """
    raiz = Path(__file__).resolve().parents[2]
    doc = (raiz / "docs" / "protocol" / "rotacion_disco_vuelo.md").read_text(
        encoding="utf-8"
    )
    assert prune.DEFAULT_DAYS == _480N_DIAS, f"o-02: plazo {prune.DEFAULT_DAYS}"
    for texto in (
        f"| Scratch del harness | {_480N_DIAS} dias |",
        f"DEFAULT_DAYS={_480N_DIAS})",
    ):
        assert doc.count(texto) == 1, f"o-02: falta {texto!r}"


@pytest.mark.parametrize(
    "variante",
    ["todas", "tres_de_cuatro", "una_de_dos", "sin_raiz"],
    ids=["todas", "tres_de_cuatro", "una_de_dos", "sin_raiz"],
)
def test_480n_n08_si_falla_mas_de_lo_que_borra_lo_dice(tmp_path, variante, monkeypatch):
    """Before: rmtree falla en la proporcion indicada, o la raiz no existe.
    During: aplica la poda y deja que el libro cuente exitos y fallos.
    After: rc es uno solo cuando fallan mas que las borradas.
    """
    mundo = _480n_mundo(tmp_path)
    if variante == "sin_raiz":
        os.rmdir(mundo.root)
        rc, fila = _480n_lanza(mundo, "--apply")
        assert rc == 1, f"n-08 {variante}: rc inesperado {rc!r}"
        assert (fila.get("borradas"), fila.get("fallidas")) == (0, 0), (
            f"n-08 {variante}: fila {fila!r}"
        )
        assert fila.get("rc") == rc, f"n-08 {variante}: fila rc {fila!r}"
        return
    cantidad = 1 if variante == "todas" else 4 if variante == "tres_de_cuatro" else 2
    sesiones = [_480n_borrador(mundo, f"s{i}") for i in range(cantidad)]
    llamadas = [0]
    original = prune.shutil.rmtree

    def rmtree_falla(path, *args, **kwargs):
        """Before: ``path`` es una candidata y ``llamadas`` cuenta intentos.
        During: simula los fallos definidos por la variante.
        After: falla o delega segun la proporcion del caso.
        """
        llamadas[0] += 1
        falla = (
            variante == "todas"
            or (variante == "tres_de_cuatro" and llamadas[0] <= 3)
            or (variante == "una_de_dos" and llamadas[0] == 1)
        )
        if falla:
            raise OSError("fallo simulado")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(prune.shutil, "rmtree", rmtree_falla)
    rc, fila = _480n_lanza(mundo, "--apply")
    esperada = (
        (0, 1)
        if variante == "todas"
        else (1, 3)
        if variante == "tres_de_cuatro"
        else (1, 1)
    )
    assert (fila.get("borradas"), fila.get("fallidas")) == esperada, (
        f"n-08 {variante}: fila {fila!r}"
    )
    assert rc == (1 if esperada[1] > esperada[0] else 0), f"n-08 {variante}: rc {rc!r}"
    assert fila.get("rc") == rc, f"n-08 {variante}: fila rc {fila!r}"
    restantes = sum(path.exists() for path in sesiones)
    assert restantes == esperada[1], (
        f"n-08 {variante}: restantes {restantes!r} fila {fila!r}"
    )
