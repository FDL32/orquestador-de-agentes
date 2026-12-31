"""WOT-2026-040d: el ciclo de mutation restaura SIEMPRE el working tree pre-mutacion.

El flujo historico ``aplicar mutante -> test cae -> revertir`` revertia con
``git checkout <fichero>``, que restaura a HEAD: si el FIX del ticket aun no
esta commiteado, ese checkout lo borra entero y el test sigue cayendo por la
razon equivocada (medido 2026-07-23, dos veces en el vuelo FP-20260723b). Este
test prueba que `run_cycle` restaura la copia PRE-mutacion (fix intacto) incluso
cuando la parada del ciclo pisa el fichero, y que ademas propaga el rc real del
comando.

Cobertura del DoD del ticket:
  (a) snapshot+restore del working tree antes/despues de la mutacion.
  (c) MUTACION: un ciclo cuyo comando SOBREESCRIBE el fichero -> al terminar, el
      fichero vuelve a su contenido pre-mutacion (el fix SIN commitear sobrevive).
      Si `run_cycle` no restaurase en `finally`, la primera asercion cae.
  (d) CONTROL NEGATIVO: el rc del comando se propaga tal cual, no enmascarado.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from mutation_cycle import main, restore, run_cycle, snapshot  # noqa: E402


def test_fix_survives_destructive_revert(tmp_path):
    """(c) El fix SIN commitear sobrevive a un ciclo que pisa el fichero.

    Reproduce FP-20260723b: el fichero lleva un fix aun sin commitear; la parada
    del ciclo "revierta" pisando el fichero con basura (como hacia `git checkout
    <fichero>`); al terminar, el working tree debe tener SU contenido
    pre-mutacion, no HEAD ni la basura.
    """
    target = tmp_path / "fixme.py"
    fix_content = b"def arreglada():\n    return 42  # fix sin commitear\n"
    target.write_bytes(fix_content)
    snap = snapshot([target])

    # La parada del ciclo es un comando que pisa el fichero y sale distinto de 0
    # (simula 'el test cae'). run_cycle debe restaurar el fix en su finally.
    code = f"import pathlib,sys; pathlib.Path(r'{target!s}').write_bytes(b'basura\\n'); sys.exit(4)"
    rc = run_cycle(snap, [sys.executable, "-c", code])

    assert rc == 4, f"propaga el rc real de la parada: {rc}"
    assert target.read_bytes() == fix_content, (
        "el fix sin commitear debe sobrevivir: el ciclo restaura el working tree "
        "pre-mutacion, no HEAD"
    )


def test_run_cycle_restores_even_when_no_file_was_mutated(tmp_path):
    """(c-bis) Restaurar es idempotente: aunque la parada no toque el fichero,
    el estado pre-mutacion queda intacto y el rc real se propaga."""
    target = tmp_path / "f.txt"
    original = b"estado pre-mutacion\n"
    target.write_bytes(original)
    snap = snapshot([target])
    code = "import sys; sys.exit(7)"
    rc = run_cycle(snap, [sys.executable, "-c", code])
    assert rc == 7
    assert target.read_bytes() == original


def test_snapshot_restore_roundtrip_preserves_exact_bytes(tmp_path):
    """Round-trip binario: bytes exactos, incluyendo CRLF y bytes no-ASCII."""
    blob = b"linea1\r\nlinea2\nlinea3\x00\xff"
    target = tmp_path / "bin.dat"
    target.write_bytes(blob)

    snap = snapshot([target])
    target.write_bytes(b"mutado")
    restore(snap)

    assert target.read_bytes() == blob


def test_cli_leading_double_dash_and_restore(tmp_path):
    """El CLI descarta el `--` de fin-de-opciones y restaura el working tree."""
    target = tmp_path / "f.txt"
    original = b"cli pre-mutacion\n"
    target.write_bytes(original)

    code = f"import pathlib,sys; pathlib.Path(r'{target!s}').write_bytes(b'piso\\n'); sys.exit(6)"
    rc = main(["--", str(target), "--", sys.executable, "-c", code])

    assert rc == 6, f"propaga el rc real: {rc}"
    assert target.read_bytes() == original


# ---------------------------------------------------------------------------
# WOT-2026-040d (follow-up del bucle L950): el `except OSError` de `main()`
# atribuia al RESTORE un fallo del COMANDO. Un comando inexistente lanza
# FileNotFoundError -- que ES un OSError -- desde el `subprocess.run` de
# `run_cycle`, sube por la misma via, y el helper imprimia "no se pudo
# restaurar el snapshot" con rc=126... sobre un arbol que el `finally` YA habia
# restaurado correctamente.
#
# Por que importa: este helper existe para que un ciclo de mutation no destruya
# el fix sin commitear. Decirle al operador que el restore fallo cuando no fallo
# induce exactamente la desconfianza que el helper venia a eliminar, y rc=126
# ("ceremonia rota") oculta que el fallo real fue del comando.
#
# Convencion POSIX: 127 = command not found. 126 queda SOLO para un restore
# realmente roto.
# ---------------------------------------------------------------------------


def test_040d_missing_command_is_not_reported_as_restore_failure(tmp_path, capsys):
    """ROJO sin el fix: un comando inexistente daba rc=126 y culpaba al restore.

    El arbol DEBE quedar restaurado (el `finally` ya lo hacia bien) y el
    veredicto debe distinguir el fallo de lanzamiento del de restauracion.

    ORDEN DELIBERADO (lo levanto BA06 en el bucle L950): el snapshot se toma
    ANTES de mutar, que es el orden REAL del ciclo. Una version anterior dejaba
    el fichero ya en `original` al invocar, con lo que el restore era un no-op y
    el assert del arbol pasaba TRIVIALMENTE -- floor assertion. Se usa la API por
    partes porque el CLI fotografia AL INVOCARSE y no puede expresar
    "snapshot pre-mutacion" en una sola llamada.
    """
    target = tmp_path / "f.txt"
    original = b"pre-mutacion\n"
    target.write_bytes(original)

    snap = snapshot([target])
    target.write_bytes(b"MUTADO\n")
    assert target.read_bytes() != original, (
        "la mutacion debe estar VIVA al medir: un verde sobre una mutacion no "
        "aplicada no habla del fix"
    )

    rc = run_cycle(snap, ["comando-que-no-existe-xyz-040d"])
    err = capsys.readouterr().err

    assert rc == 127, (
        "un comando que no se puede lanzar es 'command not found' (127), no un "
        f"fallo de ceremonia del helper (126): rc={rc}"
    )
    assert "restaurar" not in err.lower(), (
        "el mensaje NO puede culpar al restore de un fallo del comando: " + err
    )
    assert target.read_bytes() == original, (
        "el working tree debe quedar restaurado igualmente (con la mutacion "
        "viva, este assert MUERDE: un restore no-op lo hace caer)"
    )


def test_040d_real_restore_failure_still_reports_126(tmp_path, capsys, monkeypatch):
    """CONTROL NEGATIVO: un restore REALMENTE roto sigue dando 126 y lo NOMBRA.

    Sin este control, el fix podria degradar a 'nunca reporto 126' y el helper
    dejaria de avisar del unico fallo que de verdad deja el arbol sucio.
    """
    import scripts.mutation_cycle as mc

    target = tmp_path / "f.txt"
    target.write_bytes(b"pre-mutacion\n")

    def _boom(_snapshot_set):
        raise OSError("disco lleno")

    monkeypatch.setattr(mc, "restore", _boom)

    rc = mc.main(["--", str(target), "--", sys.executable, "-c", "pass"])
    err = capsys.readouterr().err

    assert rc == 126, f"un fallo REAL de restore sigue siendo 126: rc={rc}"
    assert "restaurar" in err.lower(), "y debe NOMBRAR el restore: " + err


def test_040d_command_rc_is_still_propagated_verbatim(tmp_path):
    """CONTROL NEGATIVO 2: el rc de un comando que SI se lanza no cambia.

    El fix solo toca el caso 'no se pudo LANZAR'; un comando que corre y falla
    sigue propagando su rc tal cual (incluido un 126/127 propios del comando).
    """
    target = tmp_path / "f.txt"
    original = b"pre\n"
    target.write_bytes(original)

    rc = main(
        ["--", str(target), "--", sys.executable, "-c", "import sys; sys.exit(127)"]
    )

    assert rc == 127, "un 127 emitido POR EL COMANDO se propaga tal cual"
    assert target.read_bytes() == original


def test_040d_cli_missing_command_end_to_end(tmp_path, capsys):
    """Cobertura del CLI para el caso 'comando inexistente' (hallazgo 2 del gate).

    El test de regresion usa la API por partes porque necesita el snapshot
    PRE-mutacion, que `main` no puede expresar. Eso dejaba SIN cubrir la
    combinacion `main` + comando inexistente -> rc 127 + mensaje sin "restaurar",
    que es como lo invoca un operador de verdad. Este test la cierra.

    NO duplica al de regresion: aquel prueba que el arbol se restaura con la
    mutacion VIVA; este prueba que la RUTA DEL CLI clasifica bien el fallo.
    """
    target = tmp_path / "f.txt"
    original = b"cli pre-mutacion\n"
    target.write_bytes(original)

    rc = main(["--", str(target), "--", "comando-que-no-existe-xyz-cli"])
    err = capsys.readouterr().err

    assert rc == 127, f"por el CLI tambien es 'command not found' (127): rc={rc}"
    assert "no se pudo lanzar el comando" in err, err
    assert "restaurar" not in err.lower(), (
        "el CLI tampoco puede culpar al restore de un fallo del comando: " + err
    )
    assert target.read_bytes() == original


_040L_FIXED_MTIME = 1_700_000_000


def _040l_prepare_module(tmp_path):
    """Prepara el fuente bueno con su mutante de igual tamano y fecha fija."""
    module = tmp_path / "m.py"
    good = b"def f(a, b):\n    return a > b\n"
    mutant = b"def f(a, b):\n    return a < b\n"
    assert len(good) == len(mutant)
    module.write_bytes(good)
    os.utime(module, (_040L_FIXED_MTIME, _040L_FIXED_MTIME))
    return module, good, mutant


def _040l_clean_env(overrides=None):
    """Construye el entorno de los subprocesos sin variables de bytecode."""
    env = os.environ.copy()
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.pop("PYTHONPYCACHEPREFIX", None)
    if overrides:
        env.update(overrides)
    return env


def _040l_import_value(tmp_path, env=None):
    """Importa el modulo en otro proceso y devuelve el valor que imprime."""
    child_env = _040l_clean_env() if env is None else env
    result = subprocess.run(
        [sys.executable, "-c", "import m; print(m.f(2, 1))"],
        cwd=tmp_path,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _040l_cli(tmp_path, protected, command, env_overrides=None):
    """Lanza el CLI real con rutas protegidas relativas y salida capturada."""
    script = PROJECT_ROOT / "scripts" / "mutation_cycle.py"
    return subprocess.run(
        [sys.executable, str(script), "--", *protected, "--", *command],
        cwd=tmp_path,
        env=_040l_clean_env(env_overrides),
        capture_output=True,
        text=True,
        check=False,
    )


def _040l_import_only_command():
    """Devuelve un comando que importa el modulo y escribe su resultado."""
    code = (
        "import subprocess, sys; "
        "from pathlib import Path; "
        "result = subprocess.run([sys.executable, '-c', "
        "'import m; print(m.f(2, 1))'], capture_output=True, text=True, "
        "check=True); "
        "Path('o.txt').write_text(result.stdout, encoding='ascii')"
    )
    return [sys.executable, "-c", code]


def _040l_mutating_command(mutant):
    """Devuelve un comando que escribe el mutante y lo importa en otro proceso."""
    nested = "import m; print(m.f(2, 1))"
    code = (
        "import os, subprocess, sys; "
        "from pathlib import Path; "
        f"Path('m.py').write_bytes({mutant!r}); "
        f"os.utime('m.py', ({_040L_FIXED_MTIME}, {_040L_FIXED_MTIME})); "
        f"result = subprocess.run([sys.executable, '-c', {nested!r}], "
        "cwd=Path.cwd(), env=dict(os.environ), capture_output=True, "
        "text=True, check=True); "
        "Path('o.txt').write_text(result.stdout, encoding='ascii'); "
        "raise SystemExit(5)"
    )
    return [sys.executable, "-c", code]


def _040l_noop_command():
    """Devuelve un comando CLI que termina correctamente sin tocar el fuente."""
    return [sys.executable, "-c", "pass"]


def test_040l_m01_run_cycle_runs_the_mutant_despite_a_previous_pyc(
    tmp_path, monkeypatch
):
    """Protege la limpieza previa cuando run_cycle recibe un pyc del bueno."""
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    module, good, mutant = _040l_prepare_module(tmp_path)
    assert _040l_import_value(tmp_path) == "True"
    assert list((tmp_path / "__pycache__").glob("m.*.pyc"))

    snap = snapshot([module])
    module.write_bytes(mutant)
    os.utime(module, (_040L_FIXED_MTIME, _040L_FIXED_MTIME))
    rc = run_cycle(snap, _040l_import_only_command(), cwd=tmp_path)

    assert rc == 0
    assert (tmp_path / "o.txt").read_text(encoding="ascii").strip() == "False"
    assert module.read_bytes() == good


def test_040l_m02_cli_runs_the_mutant_written_by_the_command(tmp_path):
    """Protege la limpieza previa en la invocacion CLI con mutacion interna."""
    module, good, mutant = _040l_prepare_module(tmp_path)
    assert _040l_import_value(tmp_path) == "True"
    assert list((tmp_path / "__pycache__").glob("m.*.pyc"))

    result = _040l_cli(tmp_path, ["m.py"], _040l_mutating_command(mutant))

    assert result.returncode == 5
    assert (tmp_path / "o.txt").read_text(encoding="ascii").strip() == "False"
    assert module.read_bytes() == good


def test_040l_m03_the_good_code_runs_after_the_cycle(tmp_path):
    """Protege la limpieza posterior despues de restaurar el fuente bueno."""
    module, good, mutant = _040l_prepare_module(tmp_path)
    assert not list((tmp_path / "__pycache__").glob("m.*.pyc"))

    result = _040l_cli(tmp_path, ["m.py"], _040l_mutating_command(mutant))

    assert result.returncode == 5
    assert (tmp_path / "o.txt").read_text(encoding="ascii").strip() == "False"
    assert module.read_bytes() == good
    os.utime(module, (_040L_FIXED_MTIME, _040L_FIXED_MTIME))
    assert _040l_import_value(tmp_path) == "True"


def test_040l_m04_removes_other_versions_and_pytest_pycs(tmp_path):
    """Protege el patron que elimina versiones alternativas y pycs de pytest."""
    _040l_prepare_module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    pycs = [
        cache / "m.cpython-399.pyc",
        cache / "m.cpython-312-pytest-8.0.0.pyc",
        cache / "m.cpython-312.opt-1.pyc",
    ]
    for path in pycs:
        path.write_bytes(b"pyc")

    result = _040l_cli(tmp_path, ["m.py"], _040l_noop_command())

    assert result.returncode == 0
    assert not any(path.exists() for path in pycs)


def test_040l_m05_removes_nothing_else(tmp_path):
    """Protege que la purga no borre otros modulos ni ficheros no pyc."""
    _040l_prepare_module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    other_module = cache / "m2.cpython-399.pyc"
    other_file = cache / "m.nota.txt"
    other_module.write_bytes(b"pyc")
    other_file.write_bytes(b"nota")

    result = _040l_cli(tmp_path, ["m.py"], _040l_noop_command())

    assert result.returncode == 0
    assert other_module.exists()
    assert other_file.exists()


def test_040l_m05_module_name_is_matched_literally(tmp_path):
    """Protege el escape literal de nombres de modulo con metacaracteres."""
    module = tmp_path / "m[1].py"
    module.write_bytes(b"pass\n")
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    literal = cache / "m[1].cpython-399.pyc"
    similar = cache / "m1.cpython-399.pyc"
    literal.write_bytes(b"pyc")
    similar.write_bytes(b"pyc")

    result = _040l_cli(tmp_path, ["m[1].py"], _040l_noop_command())

    assert result.returncode == 0
    assert not literal.exists()
    assert similar.exists()


def test_040l_m06_a_path_that_is_not_python_is_ignored(tmp_path):
    """Protege que una ruta protegida no Python no active la purga."""
    module = tmp_path / "m.txt"
    module.write_bytes(b"texto\n")
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    pyc = cache / "m.cpython-399.pyc"
    pyc.write_bytes(b"pyc")

    result = _040l_cli(tmp_path, ["m.txt"], _040l_noop_command())

    assert result.returncode == 0
    assert pyc.exists()


def test_040l_m07_a_pyc_that_cannot_be_removed_is_reported(tmp_path):
    """Protege el aviso por stderr y la continuidad ante un candidato carpeta."""
    _040l_prepare_module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    blocked = cache / "m.cpython-399.pyc"
    blocked.mkdir()
    removable = cache / "m.cpython-400.pyc"
    removable.write_bytes(b"pyc")

    result = _040l_cli(tmp_path, ["m.py"], _040l_noop_command())

    assert result.returncode == 0
    assert str(blocked) in result.stderr
    assert "el resultado puede no valer" in result.stderr
    assert "restaurar" not in result.stderr.lower()
    assert blocked.is_dir()
    assert not removable.exists()


def test_040l_m08_that_failure_changes_neither_rc_nor_source(tmp_path):
    """Protege que un borrado fallido no suplante el rc ni impida restaurar."""
    module, good, mutant = _040l_prepare_module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    blocked = cache / "m.cpython-399.pyc"
    blocked.mkdir()
    removable = cache / "m.cpython-400.pyc"
    removable.write_bytes(b"pyc")

    result = _040l_cli(tmp_path, ["m.py"], _040l_mutating_command(mutant))

    assert result.returncode == 5
    assert (tmp_path / "o.txt").read_text(encoding="ascii").strip() == "False"
    assert module.read_bytes() == good
    assert blocked.is_dir()


def test_040l_m09_honours_pythonpycacheprefix(tmp_path):
    """Protege la purga en el prefijo de cache heredado por todos los procesos."""
    module, good, mutant = _040l_prepare_module(tmp_path)
    prefix = tmp_path / "cache-prefix"
    env = {"PYTHONPYCACHEPREFIX": str(prefix)}
    value = _040l_import_value(tmp_path, _040l_clean_env(env))
    assert value == "True"
    assert list(prefix.rglob("m.*.pyc"))
    assert not (tmp_path / "__pycache__").exists()

    result = _040l_cli(tmp_path, ["m.py"], _040l_mutating_command(mutant), env)

    assert result.returncode == 5
    assert (tmp_path / "o.txt").read_text(encoding="ascii").strip() == "False"
    assert module.read_bytes() == good
    assert not list(prefix.rglob("m.*.pyc"))
    assert not (tmp_path / "__pycache__").exists()


def test_040l_m10_a_command_that_does_not_start_still_returns_127(
    tmp_path, monkeypatch
):
    """Protege el rc 127 y la restauracion cuando el comando no arranca."""
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    module, good, mutant = _040l_prepare_module(tmp_path)
    assert _040l_import_value(tmp_path) == "True"
    snap = snapshot([module])
    module.write_bytes(mutant)
    os.utime(module, (_040L_FIXED_MTIME, _040L_FIXED_MTIME))

    missing = tmp_path / "command-that-does-not-exist-040l"
    rc = run_cycle(snap, [str(missing)], cwd=tmp_path)

    assert rc == 127
    assert module.read_bytes() == good


def test_592a_d01_successful_cycle_clears_the_mutant_pyc(tmp_path):
    """Un ciclo exitoso limpia el bytecode mutante antes de importar el bueno."""
    module, good, mutant = _040l_prepare_module(tmp_path)
    command_code = (
        "import os, subprocess, sys; "
        "from pathlib import Path; "
        f"Path('m.py').write_bytes({mutant!r}); "
        f"os.utime('m.py', ({_040L_FIXED_MTIME}, {_040L_FIXED_MTIME})); "
        "result = subprocess.run([sys.executable, '-c', 'import m; print(m.f(2, 1))'], "
        "capture_output=True, text=True, check=True); "
        "Path('o.txt').write_text(result.stdout, encoding='ascii')"
    )

    result = _040l_cli(tmp_path, ["m.py"], [sys.executable, "-c", command_code])

    assert result.returncode == 0
    assert (tmp_path / "o.txt").read_text(encoding="ascii").strip() == "False"
    assert module.read_bytes() == good
    os.utime(module, (_040L_FIXED_MTIME, _040L_FIXED_MTIME))
    assert _040l_import_value(tmp_path) == "True"


def test_592a_d02_restore_failure_still_purges_after_restore(tmp_path):
    """Si restore falla en la segunda ruta, la primera queda con el bueno y sin pyc."""
    module, good, mutant = _040l_prepare_module(tmp_path)
    other = tmp_path / "z.py"
    other.write_bytes(b"value = 1\n")
    command_code = (
        "import os, subprocess, sys; "
        "from pathlib import Path; "
        f"Path('m.py').write_bytes({mutant!r}); "
        f"os.utime('m.py', ({_040L_FIXED_MTIME}, {_040L_FIXED_MTIME})); "
        "result = subprocess.run([sys.executable, '-c', 'import m; print(m.f(2, 1))'], "
        "capture_output=True, text=True, check=True); "
        "Path('o.txt').write_text(result.stdout, encoding='ascii'); "
        "Path('z.py').unlink(); Path('z.py').mkdir()"
    )

    result = _040l_cli(tmp_path, ["m.py", "z.py"], [sys.executable, "-c", command_code])

    assert result.returncode == 126
    assert (tmp_path / "o.txt").read_text(encoding="ascii").strip() == "False"
    assert module.read_bytes() == good
    os.utime(module, (_040L_FIXED_MTIME, _040L_FIXED_MTIME))
    assert _040l_import_value(tmp_path) == "True"


@pytest.mark.parametrize(
    "case",
    ["absolute", "overlap", "parent_alias"],
    ids=["absolute", "overlap", "parent_alias"],
)
def test_592a_d03_overlapping_protected_paths_do_not_warn(tmp_path, case):
    """Las rutas solapadas no generan avisos al borrar dos veces el mismo pyc."""
    module = tmp_path / "a.py"
    sibling = tmp_path / "a.b.py"
    module.write_bytes(b"value = 1\n")
    sibling.write_bytes(b"value = 2\n")
    (tmp_path / "sub").mkdir()
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    own_pyc = cache / "a.cpython-399.pyc"
    sibling_pyc = cache / "a.b.cpython-399.pyc"
    own_pyc.write_bytes(b"pyc")
    sibling_pyc.write_bytes(b"pyc")
    protected = {
        "absolute": ["a.py", str(module.absolute())],
        "overlap": ["a.py", "a.b.py"],
        "parent_alias": ["a.py", "sub/../a.py"],
    }[case]

    result = _040l_cli(tmp_path, protected, _040l_noop_command())

    assert result.returncode == 0
    assert result.stderr == ""
    assert not own_pyc.exists()


def test_592a_d04_listing_permission_failure_is_reported(monkeypatch, tmp_path, capsys):
    """Un fallo de listado se avisa, no escapa, y conserva el pyc."""
    from mutation_cycle import purge_pyc

    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    module, _, _ = _040l_prepare_module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    pyc = cache / "m.cpython-399.pyc"
    pyc.write_bytes(b"pyc")
    original_listdir = os.listdir
    original_scandir = os.scandir

    def blocked_listdir(path):
        if Path(path) == cache:
            raise PermissionError("denegado")
        return original_listdir(path)

    def blocked_scandir(path):
        if Path(path) == cache:
            raise PermissionError("denegado")
        return original_scandir(path)

    monkeypatch.setattr(os, "listdir", blocked_listdir)
    monkeypatch.setattr(os, "scandir", blocked_scandir)
    purge_pyc([module])

    err = capsys.readouterr().err
    assert str(cache) in err
    assert "el resultado puede no valer" in err
    assert pyc.exists()


def test_592a_d05_missing_or_file_cache_is_silent(tmp_path):
    """Una cache ausente o sustituida por fichero no produce error ni aviso."""
    module, _, _ = _040l_prepare_module(tmp_path)

    missing = _040l_cli(tmp_path, ["m.py"], _040l_noop_command())
    assert missing.returncode == 0
    assert missing.stderr == ""

    cache = tmp_path / "__pycache__"
    cache.write_bytes(b"not a directory")
    file_cache = _040l_cli(tmp_path, ["m.py"], _040l_noop_command())
    assert file_cache.returncode == 0
    assert file_cache.stderr == ""
    assert module.exists()


def test_592a_d06_only_the_protected_module_pyc_is_removed(tmp_path):
    """El CLI mantiene modulos vecinos, sufijos distintos y subcarpetas."""
    _module, _, _ = _040l_prepare_module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    own = cache / "m.cpython-399.pyc"
    other_module = cache / "m2.cpython-399.pyc"
    other_suffix = cache / "m.nota-pyc"
    nested = cache / "sub" / "m.cpython-399.pyc"
    for path in (own, other_module, other_suffix, nested):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"pyc")

    result = _040l_cli(tmp_path, ["m.py"], _040l_noop_command())

    assert result.returncode == 0
    assert result.stderr == ""
    assert not own.exists()
    assert other_module.exists()
    assert other_suffix.exists()
    assert nested.exists()


def test_592a_d07_fnmatch_preserves_platform_case_behavior(tmp_path):
    """El nombre con mayuscula sigue la semantica de fnmatch del sistema."""
    _module, _, _ = _040l_prepare_module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    upper = cache / "M.cpython-399.pyc"
    upper.write_bytes(b"pyc")

    result = _040l_cli(tmp_path, ["m.py"], _040l_noop_command())

    assert result.returncode == 0
    assert result.stderr == ""
    assert upper.exists() is not (os.name == "nt")
