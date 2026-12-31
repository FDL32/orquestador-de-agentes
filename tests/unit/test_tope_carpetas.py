from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
TOOL_LAUNCH = "mcp__t3-code__t3_thread_launch"


def _load_tope():
    """Carga el modulo real solo cuando una prueba lo necesita.

    Before: el fichero del detector vive bajo la raiz del repositorio.
    During: importa el fichero por ruta, sin registrarlo como dependencia global.
    After: devuelve un modulo aislado para la prueba actual.
    """
    path = ROOT / "scripts" / "flight" / "tope_carpetas.py"
    spec = importlib.util.spec_from_file_location("tope_carpetas_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tree(tmp_path: Path, count: int = 0) -> Path:
    """Construye un arbol de juguete con un repositorio comun controlado.

    Before: ``tmp_path`` es un directorio temporal vacio.
    During: crea la configuracion del hook y ``.git/worktrees`` sintetico.
    After: devuelve un arbol que nunca toca el Git real del repositorio.
    """
    tree = tmp_path / "tree"
    common = tmp_path / "common"
    (tree / ".claude").mkdir(parents=True)
    (tree / ".agent" / "config").mkdir(parents=True)
    (tree / ".agent" / "hooks").mkdir(parents=True)
    (common / ".git" / "worktrees").mkdir(parents=True)
    for index in range(count):
        (common / ".git" / "worktrees" / f"c{index}").mkdir()
    (tree / ".git").write_text(
        f"gitdir: {common}/.git/worktrees/c0\n", encoding="utf-8"
    )
    shutil.copy2(HOOK, tree / ".agent" / "hooks" / "guard_model_level.py")
    (tree / "scripts" / "flight").mkdir(parents=True, exist_ok=True)
    source = ROOT / "scripts" / "flight" / "tope_carpetas.py"
    if source.is_file():
        shutil.copy2(source, tree / "scripts" / "flight" / "tope_carpetas.py")
    config = {
        "ensemble_registry": {
            "roles": {"U4": {"nivel": "base"}},
            "backend_keys": {
                "BA_TEST": {
                    "backend": "opencode",
                    "model": "opencode/test-model",
                    "status": "active",
                    "niveles": ["base"],
                    "acceso": "cuenta_propia",
                    "familia": "opencode",
                },
                "BA_CODEX": {
                    "backend": "codex",
                    "model": "gpt-5.6-luna",
                    "status": "active",
                    "niveles": ["base"],
                    "acceso": "cuenta_propia",
                    "familia": "codex",
                },
            },
        },
        "asignaciones": {
            "co": {"candidatos": [{"backend_key": "BA_TEST"}]},
            "supervisora": {"candidatos": [{"backend_key": "BA_TEST"}]},
            "im.revisor": {"candidatos": [{"backend_key": "BA_TEST"}]},
            "tr.triador": {"candidatos": [{"backend_key": "BA_TEST"}]},
            "im.builder": {"candidatos": [{"backend_key": "BA_CODEX"}]},
        },
    }
    (tree / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tree / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    return tree


def _load_stall():
    """Carga el detector de stall por su ruta dentro de la prueba.

    Before: el fichero del detector esta bajo la raiz del repositorio.
    During: crea un modulo aislado con ``spec_from_file_location``.
    After: devuelve el modulo cargado sin registrar dependencias globales.
    """
    spec = importlib.util.spec_from_file_location(
        "stall_carpetas_test", ROOT / "scripts" / "flight" / "flight_stall_check.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _flight(tree: Path, sessions: list[dict] | None = None) -> Path:
    """Crea un vuelo de juguete y fija su ruta para el subprocess del hook.

    Before: ``tree`` ya contiene la configuracion del gancho.
    During: escribe roster, registro opcional y marcador de entorno.
    After: devuelve el vuelo y deja el subprocess aislado en ``tree``.
    """
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    if sessions is not None:
        (flight / "session_registry.json").write_text(
            json.dumps({"sessions": sessions}), encoding="utf-8"
        )
    (tree / ".test_flight_dir").write_text(str(flight), encoding="utf-8")
    return flight


def _run(payload: dict, cwd: Path):
    """Lanza directamente el hook dentro del arbol de juguete.

    Before: ``payload`` es una llamada MCP y ``cwd`` tiene un vuelo sintetico.
    During: ejecuta ``guard_model_level.py`` con entorno aislado.
    After: devuelve stdout, stderr y rc del hook sin usar Git.
    """
    flight = (cwd / ".test_flight_dir").read_text(encoding="utf-8")
    env = {
        **os.environ,
        "FLIGHT_DIR": flight,
        "AGENT_MOTOR_ROOT": str(ROOT),
        "PYTHONPATH": str(ROOT),
    }
    return subprocess.run(
        [sys.executable, str(cwd / ".agent" / "hooks" / "guard_model_level.py")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        check=False,
    )


def _payload(puesto: str, *, tool_name: str = TOOL_LAUNCH) -> dict:
    """Construye el payload minimo con una celda valida.

    Before: ``puesto`` identifica el rol que se lanza.
    During: añade modelo, cabecera CELDA y estrategia opcional del worktree.
    After: devuelve un diccionario listo para ``_run``.
    """
    family = "codex" if puesto == "im.builder" else "claude"
    model = "gpt-5.6-luna" if family == "codex" else "opencode/test-model"
    tool_input = {
        "modelSelection": {"instanceId": "test", "model": model},
        "title": f"CELDA puesto={puesto} familia_autor={family}",
        "task": f"CELDA puesto={puesto} familia_autor={family}",
    }
    if tool_name == TOOL_LAUNCH:
        tool_input["workspaceStrategy"] = {
            "type": "existing_worktree",
            "worktreePath": "C:/juguete/nueva",
        }
    else:
        tool_input = {
            "target": {"providerInstanceId": "test", "model": model},
            "task": f"CELDA puesto={puesto} familia_autor={family}",
        }
    return {"tool_name": tool_name, "tool_input": tool_input}


def _motor(tmp_path: Path, kind: str, count: int = 0) -> Path:
    """Construye un motor principal o un worktree con el marcador solicitado.

    Before: ``kind`` describe la forma de `.git` del caso.
    During: crea solo carpetas y bytes dentro de ``tmp_path``.
    After: devuelve la ruta que se asignará a ``CFG.motor``.
    """
    motor = tmp_path / f"motor-{kind}"
    common = tmp_path / f"common-{kind}"
    if kind == "principal":
        (motor / ".git" / "worktrees").mkdir(parents=True)
        for index in range(count):
            (motor / ".git" / "worktrees" / f"c{index}").mkdir()
    elif kind == "pointer":
        (common / ".git" / "worktrees").mkdir(parents=True)
        for index in range(count):
            (common / ".git" / "worktrees" / f"c{index}").mkdir()
        (motor / ".git").parent.mkdir(parents=True, exist_ok=True)
        (motor / ".git").write_text(
            f"gitdir: {common}/.git/worktrees/c0\n", encoding="utf-8"
        )
    elif kind == "ilegible":
        motor.mkdir(parents=True)
        (motor / ".git").write_bytes(b"\xff\xfe")
    elif kind == "sin_gitdir":
        motor.mkdir(parents=True)
        (motor / ".git").write_text("otra cosa", encoding="utf-8")
    return motor


@pytest.mark.parametrize(
    "puesto, count",
    [
        ("im.revisor", 299),
        ("im.revisor", 300),
        ("tr.triador", 299),
        ("tr.triador", 300),
    ],
    ids=["revisor-299", "revisor-300", "triador-299", "triador-300"],
)
def test_l01_tope_al_lanzar(tmp_path, puesto, count):
    """L-01: el gancho niega el lanzamiento al llegar a 300.

    Before: el comun de Git de juguete tiene 299 o 300 entradas.
    During: lanza una celda de revision mediante el hook directo.
    After: 299 pasa; 300 termina con rc 2 y menciona el tope.
    """
    tree = _tree(tmp_path, count)
    _flight(tree, [{"worktree": "C:/juguete/vieja"}, {}])
    result = _run(_payload(puesto), tree)
    expected = 0 if count == 299 else 2
    case_id = puesto.split(".")[-1] + f"-{count}"
    assert result.returncode == expected, (
        f"l-01 {case_id}: rc inesperado {result.stdout} {result.stderr}"
    )
    if count == 300:
        assert "hay 300" in result.stderr, f"l-01 {case_id}: falta el tope"


@pytest.mark.parametrize("puesto", ["co", "supervisora"], ids=["co", "supervisora"])
def test_l02_puesto_exento_pasa(tmp_path, puesto):
    """L-02: coordinadora y supervisora no consumen el tope.

    Before: hay 300 carpetas de trabajo registradas.
    During: lanza el puesto exento con el hook directo.
    After: el lanzamiento termina con rc 0.
    """
    tree = _tree(tmp_path, 300)
    _flight(tree, [{"worktree": "C:/juguete/vieja"}, {}])
    result = _run(_payload(puesto), tree)
    assert result.returncode == 0, (
        f"l-02 exento {puesto}: rc inesperado {result.stdout} {result.stderr}"
    )


def test_l02_carpeta_registrada_pasa(tmp_path):
    """L-02: una carpeta existente en el registro se puede reutilizar.

    Before: el registro contiene la ruta vieja.
    During: lanza a la misma carpeta, escrita de otra forma que su sistema iguala.
    After: el gancho acepta el lanzamiento aunque haya 300 carpetas.
    """
    tree = _tree(tmp_path, 300)
    _flight(tree, [{"worktree": "C:/juguete/vieja"}, {}])
    payload = _payload("tr.triador")
    # Case and backslashes name the same folder only on Windows.
    same = "c:\\JUGUETE\\Vieja\\" if os.name == "nt" else "C:/juguete/./vieja/"
    payload["tool_input"]["workspaceStrategy"]["worktreePath"] = same
    result = _run(payload, tree)
    assert result.returncode == 0, (
        f"l-02 registrada: rc inesperado {result.stdout} {result.stderr}"
    )


def test_l02_sin_registro_se_niega(tmp_path):
    """L-02: una ruta reutilizable sin registro no pasa el tope.

    Before: hay 300 carpetas y no existe ``session_registry.json``.
    During: intenta lanzar a una carpeta que no consta en el vuelo.
    After: el gancho devuelve rc 2 con el numero contado.
    """
    tree = _tree(tmp_path, 300)
    flight = _flight(tree, [{"worktree": "C:/juguete/vieja"}, {}])
    (flight / "session_registry.json").unlink()
    payload = _payload("tr.triador")
    payload["tool_input"]["workspaceStrategy"]["worktreePath"] = "c:\\JUGUETE\\Vieja\\"
    result = _run(payload, tree)
    assert result.returncode == 2, "l-02 sin registro: debia negar"
    assert "hay 300" in result.stderr, "l-02 sin registro: falta el tope"


def test_l02_carpeta_nueva_no_se_da_por_registrada(tmp_path):
    """L-02: ``type=worktree`` no reutiliza la ruta registrada.

    Before: el registro contiene una carpeta distinta de la solicitada.
    During: lanza con ``worktree`` hacia la ruta registrada.
    After: el gancho devuelve rc 2 y conserva el remedio del tope.
    """
    tree = _tree(tmp_path, 300)
    _flight(tree, [{"worktree": "C:/juguete/vieja"}, {}])
    payload = _payload("tr.triador")
    payload["tool_input"]["workspaceStrategy"] = {
        "type": "worktree",
        "worktreePath": "C:/juguete/vieja",
    }
    result = _run(payload, tree)
    assert result.returncode == 2, "l-02 nueva: debia negar"
    assert "hay 300" in result.stderr, "l-02 nueva: falta el tope"


def test_l02_los_hijos_no_se_miran(tmp_path):
    """L-02: delegate_task de una sesion registrada no cuenta carpetas.

    Before: la sesion de implantacion esta activa y hay 300 carpetas.
    During: ejecuta el gancho de hijos con cabecera CELDA en ``task``.
    After: el dispatch hijo termina con rc 0.
    """
    tree = _tree(tmp_path, 300)
    _flight(tree, [{"role": "implantacion", "status": "ACTIVA", "worktree": str(tree)}])
    result = _run(_payload("im.builder", tool_name="mcp__t3-code__delegate_task"), tree)
    assert result.returncode == 0, (
        f"l-02 hijos: el hijo no debia mirar el tope {result.stdout} {result.stderr}"
    )


def test_l03_sin_poder_contar_se_niega(tmp_path):
    """L-03: un ``worktrees`` que no es directorio cierra el lanzamiento.

    Before: el contador encuentra un fichero en lugar de la carpeta worktrees.
    During: ejecuta un lanzamiento de revisor con el hook directo.
    After: devuelve rc 2 y explica que no puede contar.
    """
    tree = _tree(tmp_path, 0)
    common = (
        Path(tree / ".git").read_text(encoding="utf-8").split("gitdir: ", 1)[1].strip()
    )
    worktrees = Path(common).parent
    shutil.rmtree(worktrees)
    worktrees.write_text("x", encoding="utf-8")
    _flight(tree, [{"worktree": "C:/juguete/vieja"}, {}])
    result = _run(_payload("im.revisor"), tree)
    assert result.returncode == 2, "l-03 se niega: rc inesperado"
    assert "no se pueden contar" in result.stderr, "l-03 se niega: falta diagnostico"


def test_l03_sin_poder_contar_la_coordinadora_pasa(tmp_path):
    """L-03: el puesto coordinador conserva su excepcion ante un contador roto.

    Before: ``worktrees`` es un fichero ilegible para el contador.
    During: ejecuta el lanzamiento de coordinadora.
    After: el gancho devuelve rc 0.
    """
    tree = _tree(tmp_path, 0)
    common = (
        Path(tree / ".git").read_text(encoding="utf-8").split("gitdir: ", 1)[1].strip()
    )
    worktrees = Path(common).parent
    shutil.rmtree(worktrees)
    worktrees.write_text("x", encoding="utf-8")
    _flight(tree, [{"worktree": "C:/juguete/vieja"}, {}])
    result = _run(_payload("co"), tree)
    assert result.returncode == 0, (
        f"l-03 coordinadora: rc inesperado {result.stdout} {result.stderr}"
    )


@pytest.mark.parametrize(
    "count", [229, 230, 299, 300], ids=["229", "230", "299", "300"]
)
def test_l04_avisa_por_numero(tmp_path, count):
    """L-04: el detector clasifica el numero de carpetas por sus dos limites.

    Before: el motor sintetico tiene ``count`` entradas en worktrees.
    During: ejecuta ``avisos`` antes de la fecha de vigilancia de pasadas.
    After: devuelve nada, AVISO, AVISO o URGENTE segun el numero.
    """
    module = _load_stall()
    motor = _motor(tmp_path, "pointer", count)
    now = dt.datetime(2027, 1, 4, 12, tzinfo=dt.timezone.utc)
    module.CFG = types.SimpleNamespace(motor=motor)
    module.time = types.SimpleNamespace(time=lambda: now.timestamp())
    out = {}
    found = module.check_carpetas(out)
    found = [item for item in found if item[0] == "carpetas-tope"]
    expected = (
        []
        if count == 229
        else [("carpetas-tope", "AVISO" if count < 300 else "URGENTE", "")]
    )
    assert [item[:2] for item in found] == [item[:2] for item in expected], (
        f"l-04 numero {count}: nivel inesperado"
    )


def test_l04_cuenta_desde_el_arbol_principal(tmp_path):
    """L-04: un motor principal cuenta su propio ``.git/worktrees``.

    Before: el motor principal tiene 230 entradas locales.
    During: ejecuta ``check_carpetas`` sobre el arbol principal.
    After: aparece un AVISO de carpetas.
    """
    module = _load_stall()
    motor = _motor(tmp_path, "principal", 230)
    now = dt.datetime(2027, 1, 4, 12, tzinfo=dt.timezone.utc)
    module.CFG = types.SimpleNamespace(motor=motor)
    module.time = types.SimpleNamespace(time=lambda: now.timestamp())
    out = {}
    found = module.check_carpetas(out)
    found = [item for item in found if item[0] == "carpetas-tope"]
    assert [item[:2] for item in found] == [("carpetas-tope", "AVISO")], (
        "l-04 principal: falta aviso"
    )


@pytest.mark.parametrize(
    "kind",
    ["ilegible", "sin_gitdir", "no_existe"],
    ids=["ilegible", "sin_gitdir", "no_existe"],
)
def test_l04_si_no_puede_mirar_queda_ciego(tmp_path, kind):
    """L-04: un motor no legible propaga el error y deja marcada la ceguera.

    Before: el marcador Git es ilegible, invalido o inexistente.
    During: ejecuta ``check_carpetas`` con el reloj antes de la fecha de vigilancia.
    After: se propaga el error esperado y ``carpetas_ciego`` queda verdadero.
    """
    module = _load_stall()
    motor = (
        tmp_path / "motor-no-existe" if kind == "no_existe" else _motor(tmp_path, kind)
    )
    module.CFG = types.SimpleNamespace(motor=motor)
    module.time = types.SimpleNamespace(
        time=lambda: dt.datetime(2027, 1, 4, 12, tzinfo=dt.timezone.utc).timestamp()
    )
    out = {}
    with pytest.raises((OSError, ValueError)):
        module.check_carpetas(out)
    assert out["carpetas_ciego"] is True, f"l-04 ciego {kind}: no quedo ciego"


def test_l04_el_tick_lo_ejecuta(tmp_path):
    """L-04: el detector carpetas esta cableado en ``_detect``.

    Before: el motor sintetico tiene 300 entradas y reloj previo al 5 de enero.
    During: ejecuta solo el detector carpetas.
    After: devuelve un tope URGENTE y no queda ciego.
    """
    module = _load_stall()
    motor = _motor(tmp_path, "pointer", 300)
    module.CFG = types.SimpleNamespace(motor=motor)
    module.time = types.SimpleNamespace(
        time=lambda: dt.datetime(2027, 1, 4, 12, tzinfo=dt.timezone.utc).timestamp()
    )
    out = {}
    assert "carpetas" in module.DETECTOR_NAMES, "l-04 tick: falta detector"
    found, broke = module._detect(out, {}, "carpetas")
    assert [item[:2] for item in found if item[0] == "carpetas-tope"] == [
        ("carpetas-tope", "URGENTE")
    ], "l-04 tick: nivel inesperado"
    assert broke is False, "l-04 tick: detector roto"


@pytest.mark.parametrize("kind", ["ciego", "visto"], ids=["ciego", "visto"])
def test_l04_reconcile(tmp_path, kind, monkeypatch):
    """L-04: reconcile conserva claves ciegas y borra las ya no visibles.

    Before: el ledger tiene un tope de carpetas ya avisado.
    During: mide con marcador ilegible o con una sola carpeta y reconcilia.
    After: el ciego conserva la clave; el visto la elimina sin avisar de verdad.
    """
    module = _load_stall()
    ops = tmp_path / "ops"
    ops.mkdir()
    ca = module._load_alert()
    ca.configure(str(ops))
    ca.notify = lambda *args, **kwargs: 0
    ca.remove_toast = lambda *args, **kwargs: True
    ca.clear_group = lambda *args, **kwargs: True
    ca.mark_seen("carpetas-tope", "URGENTE", "stall")
    motor = _motor(tmp_path, "ilegible" if kind == "ciego" else "pointer", 1)
    module.CFG = types.SimpleNamespace(motor=motor)
    module.time = types.SimpleNamespace(
        time=lambda: dt.datetime(2027, 1, 4, 12, tzinfo=dt.timezone.utc).timestamp()
    )
    out = {}
    if kind == "ciego":
        with pytest.raises((OSError, ValueError)):
            module.check_carpetas(out)
        found = []
    else:
        found = module.check_carpetas(out)
    module._reconcile(ca, out, found, types.SimpleNamespace(dry_run=False))
    state = ca.load_state()
    expected = kind == "ciego"
    assert ("event:carpetas-tope" in state) is expected, (
        f"l-04 reconcile {kind}: estado incorrecto"
    )


@pytest.mark.parametrize(
    "hours, level",
    [(2, None), (3, None), (4, "AVISO"), (24, "AVISO"), (25, "URGENTE")],
    ids=["h2", "h3", "h4", "h24", "h25"],
)
def test_l05_horas_desde_la_ultima_buena(tmp_path, hours, level):
    """L-05: las horas desde la ultima pasada buena tienen limites estrictos.

    Before: el libro contiene una pasada aplicada con rc 0.
    During: consulta la antiguedad a las 12:00Z del 6 de enero.
    After: devuelve nada, AVISO o URGENTE segun la tabla del contrato.
    """
    module = _load_tope()
    libro = tmp_path / "book.jsonl"
    ts = dt.datetime(2027, 1, 6, 12, tzinfo=dt.timezone.utc) - dt.timedelta(hours=hours)
    libro.write_text(
        json.dumps({"ts": ts.isoformat(), "aplicado": True, "rc": 0}) + "\n",
        encoding="utf-8",
    )
    found = module.avisos(
        tmp_path, dt.datetime(2027, 1, 6, 12, tzinfo=dt.timezone.utc), libro
    )
    case_id = f"h{hours}"
    expected = [] if level is None else [("carpetas-retirada", level)]
    assert [(key, item_level) for key, item_level, _ in found] == expected, (
        f"l-05 horas {case_id}: nivel inesperado"
    )


@pytest.mark.parametrize("kind", ["fallida", "en_seco"], ids=["fallida", "en_seco"])
def test_l05_pasadas_que_no_cuentan(tmp_path, kind):
    """L-05: una pasada fallida o en seco no sustituye a la ultima buena.

    Before: hay una pasada buena de hace 25 horas y una fila posterior no valida.
    During: cambia rc o aplicado en la fila posterior.
    After: el detector mantiene URGENTE por la buena antigua.
    """
    module = _load_tope()
    now = dt.datetime(2027, 1, 6, 12, tzinfo=dt.timezone.utc)
    good = now - dt.timedelta(hours=25)
    later = now - dt.timedelta(hours=1)
    bad = {
        "ts": later.isoformat(),
        "aplicado": kind != "en_seco",
        "rc": 1 if kind == "fallida" else 0,
    }
    libro = tmp_path / "book.jsonl"
    libro.write_text(
        json.dumps({"ts": good.isoformat(), "aplicado": True, "rc": 0})
        + "\n"
        + json.dumps(bad)
        + "\n",
        encoding="utf-8",
    )
    found = module.avisos(tmp_path, now, libro)
    assert [(key, level) for key, level, _ in found] == [
        ("carpetas-retirada", "URGENTE")
    ], f"l-05 no cuenta {kind}: no fue urgente"


def test_l05_linea_rota_se_ignora(tmp_path):
    """L-05: una linea JSON rota no invalida la pasada buena anterior.

    Before: el libro tiene una pasada buena de hace dos horas y una linea truncada.
    During: recorre el libro en orden inverso.
    After: no emite aviso de retirada.
    """
    module = _load_tope()
    now = dt.datetime(2027, 1, 6, 12, tzinfo=dt.timezone.utc)
    libro = tmp_path / "book.jsonl"
    ts = now - dt.timedelta(hours=2)
    libro.write_text(
        json.dumps({"ts": ts.isoformat(), "aplicado": True, "rc": 0}) + "\n{roto\n",
        encoding="utf-8",
    )
    found = module.avisos(tmp_path, now, libro)
    assert [(key, level) for key, level, _ in found] == [], (
        "l-05 rota: aviso inesperado"
    )


def test_l05_sin_libro(tmp_path):
    """L-05: sin libro de pasadas se informa de que nunca hubo una buena.

    Before: el repositorio existe pero el libro no.
    During: consulta avisos despues del inicio de vigilancia.
    After: devuelve URGENTE y el texto contiene ``nunca``.
    """
    module = _load_tope()
    found = module.avisos(
        tmp_path,
        dt.datetime(2027, 1, 6, 12, tzinfo=dt.timezone.utc),
        tmp_path / "missing.jsonl",
    )
    assert [(key, level) for key, level, _ in found] == [
        ("carpetas-retirada", "URGENTE")
    ], "l-05 sin libro: nivel inesperado"
    assert "nunca" in found[0][2], "l-05 sin libro: falta nunca"


@pytest.mark.parametrize(
    "when, expected",
    [
        (dt.datetime(2027, 1, 4, 23, 59, tzinfo=dt.timezone.utc), []),
        (dt.datetime(2027, 1, 5, tzinfo=dt.timezone.utc), ["URGENTE"]),
    ],
    ids=["vispera", "dia"],
)
def test_l05_fecha_de_inicio(tmp_path, when, expected):
    """L-05: la vigilancia comienza exactamente el 5 de enero.

    Before: el libro no existe y el motor no tiene carpetas de trabajo.
    During: consulta avisos en la vispera o el dia de inicio.
    After: solo el segundo caso devuelve URGENTE.
    """
    module = _load_tope()
    found = module.avisos(tmp_path, when, tmp_path / "missing.jsonl")
    case_id = "dia" if when.date().isoformat() == "2027-01-05" else "vispera"
    expected_rows = [("carpetas-retirada", level) for level in expected]
    assert [(key, level) for key, level, _ in found] == expected_rows, (
        f"l-05 fecha {case_id}: nivel inesperado"
    )


@pytest.mark.parametrize(
    "variante",
    ["h30", "h50", "fallida", "en_seco", "sin_libro", "vispera"],
    ids=["h30", "h50", "fallida", "en_seco", "sin_libro", "vispera"],
)
def test_480n_n09_el_tick_avisa_si_nadie_poda(tmp_path, variante):
    """Before: el libro de podas tiene una buena antigua o no existe.
    During: consulta el tick en la fecha de vigilancia y aplica sus limites.
    After: avisa solo cuando no hay una poda aplicada y buena en 48 horas.
    """
    module = _load_tope()
    ahora = dt.datetime(2027, 1, 8, 12, tzinfo=dt.timezone.utc)
    retirada = tmp_path / "retirada.jsonl"
    retirada.write_text(
        json.dumps(
            {
                "ts": (ahora - dt.timedelta(hours=1)).isoformat(),
                "aplicado": True,
                "rc": 0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    podas = tmp_path / "borradores.jsonl"
    if variante != "sin_libro" and variante != "vispera":
        filas = [
            {
                "ts": (
                    ahora - dt.timedelta(hours=30 if variante == "h30" else 50)
                ).isoformat(),
                "aplicado": True,
                "rc": 0,
            }
        ]
        if variante in ("fallida", "en_seco"):
            filas.append(
                {
                    "ts": (ahora - dt.timedelta(hours=1)).isoformat(),
                    "aplicado": variante != "en_seco",
                    "rc": 1 if variante == "fallida" else 0,
                }
            )
        podas.write_text(
            "\n".join(json.dumps(fila) for fila in filas) + "\n", encoding="utf-8"
        )
    reloj = (
        ahora
        if variante != "vispera"
        else dt.datetime(2027, 1, 7, 23, 59, tzinfo=dt.timezone.utc)
    )
    found = module.avisos(tmp_path, reloj, retirada, podas)
    esperado = (
        [] if variante in ("h30", "vispera") else [("carpetas-borradores", "AVISO")]
    )
    actual = [(clave, nivel) for clave, nivel, _ in found]
    assert actual == esperado, f"n-09 {variante}: avisos inesperados {actual!r}"


def test_480n_n09o_la_orden_escribe_donde_mira_el_tick(tmp_path):
    """Before: el protocolo contiene la orden diaria de poda.
    During: localiza la unica linea de aplicacion y extrae su libro.
    After: la orden incluye flights-root y apunta al mismo libro que el tick.
    """
    del tmp_path
    module = _load_tope()
    doc = (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "protocol"
        / "rotacion_disco_vuelo.md"
    ).read_text(encoding="utf-8")
    lineas = [
        linea
        for linea in doc.splitlines()
        if 'prune_session_scratch.py" --apply' in linea
    ]
    assert len(lineas) == 1, f"n-09o: lineas de orden inesperadas {lineas!r}"
    linea = lineas[0]
    assert "--flights-root" in linea, f"n-09o: falta flights-root {linea!r}"
    libro = linea.split("--libro", 1)[1].strip().split('"', 2)[1].replace("\\", "/")
    assert libro == module.PODAS.as_posix(), f"n-09o: libro inesperado {libro!r}"


@pytest.mark.parametrize(
    "caso",
    ["h47", "h49", "fallida", "espera", "sin_libro", "vispera"],
    ids=["h47", "h49", "fallida", "espera", "sin_libro", "vispera"],
)
def test_480p_el_tick_avisa_si_nadie_rota(tmp_path, caso):
    """r-12: el tick avisa si no hay una rotacion buena reciente.

    Before: el libro tiene una pasada buena, fallida, en espera o no existe.
    During: consulta ``avisos`` con el reloj de enero.
    After: ``archivo-rotacion`` solo aparece despues de 48 horas o sin libro.
    """
    module = _load_tope()
    now = dt.datetime(2027, 1, 20, 12, tzinfo=dt.timezone.utc)
    git_common = tmp_path / "git"
    (git_common / "worktrees").mkdir(parents=True)
    data = tmp_path / "d"
    (data / "worktrees").mkdir(parents=True)
    book = data / "rotacion.jsonl"
    rows = {
        "h47": [(47, True, 0)],
        "h49": [(49, True, 0)],
        "fallida": [(60, True, 0), (1, True, 1)],
        "espera": [(60, True, 0), (1, False, 0)],
    }
    if caso in rows:
        book.write_text(
            "".join(
                json.dumps(
                    {
                        "ts": (now - dt.timedelta(hours=h)).isoformat(),
                        "aplicado": applied,
                        "rc": rc,
                    }
                )
                + "\n"
                for h, applied, rc in rows[caso]
            ),
            encoding="utf-8",
        )
    clock = (
        now
        if caso != "vispera"
        else dt.datetime(2027, 1, 11, 23, 59, tzinfo=dt.timezone.utc)
    )
    found = module.avisos(
        git_common,
        clock,
        data / "worktrees" / "barridos.jsonl",
        data / "worktrees" / "borradores.jsonl",
    )
    actual = [(key, level) for key, level, _ in found if key == "archivo-rotacion"]
    expected = [] if caso in {"h47", "vispera"} else [("archivo-rotacion", "AVISO")]
    assert actual == expected, f"r-12 {caso}: avisos: {actual!r}"


@pytest.mark.parametrize(
    "caso",
    ["h47", "h49", "sin_libro", "vispera"],
    ids=["h47", "h49", "sin_libro", "vispera"],
)
def test_480q_el_tick_avisa_si_nadie_copia(tmp_path, caso):
    """q-10: el tick avisa si no hay una copia nocturna reciente.

    Before: la fecha de vigilancia puede estar antes o después del limite de 48 horas.
    During: consulta ``avisos`` con un libro de copias bueno, viejo o ausente.
    After: ``archivo-copia`` aparece solo cuando corresponde.
    """
    module = _load_tope()
    ahora = dt.datetime(2027, 1, 14, 12, tzinfo=dt.timezone.utc)
    git_common = tmp_path / "git"
    (git_common / "worktrees").mkdir(parents=True)
    data = tmp_path / "d"
    (data / "worktrees").mkdir(parents=True)
    libro = data / "copias.jsonl"
    filas = {"h47": 47, "h49": 49}
    if caso in filas:
        libro.write_text(
            json.dumps(
                {
                    "ts": (ahora - dt.timedelta(hours=filas[caso])).isoformat(),
                    "aplicado": True,
                    "rc": 0,
                }
            )
            + "\n",
            encoding="utf-8",
        )
    reloj = (
        ahora
        if caso != "vispera"
        else dt.datetime(2027, 1, 11, 23, 59, tzinfo=dt.timezone.utc)
    )
    found = module.avisos(
        git_common,
        reloj,
        data / "worktrees" / "barridos.jsonl",
        data / "worktrees" / "borradores.jsonl",
    )
    actual = [(key, level) for key, level, _ in found if key == "archivo-copia"]
    expected = [] if caso in {"h47", "vispera"} else [("archivo-copia", "AVISO")]
    assert actual == expected, f"q-10 {caso}: avisos: {actual}"


@pytest.mark.parametrize("caso", ["h47", "h49", "solo_esperas"])
def test_480s_s13_el_tick_avisa(tmp_path, caso):
    """Avisa por la ausencia de una pasada buena de la base de opencode.

    Before: ``opencode.jsonl`` tiene una pasada buena reciente o solo esperas.
    During: consulta ``avisos`` en el reloj de vigilancia.
    After: h47 no avisa y h49 o solo esperas producen ``archivo-opencode``.
    """
    module = _load_tope()
    ahora = dt.datetime(2027, 2, 1, 12, tzinfo=dt.timezone.utc)
    git_common = tmp_path / "git"
    (git_common / "worktrees").mkdir(parents=True)
    data = tmp_path / "d"
    (data / "worktrees").mkdir(parents=True)
    book = data / "opencode.jsonl"
    if caso == "h47":
        rows = [
            {
                "ts": (ahora - dt.timedelta(hours=47)).isoformat(),
                "aplicado": True,
                "rc": 0,
            }
        ]
    elif caso == "h49":
        rows = [
            {
                "ts": (ahora - dt.timedelta(hours=49)).isoformat(),
                "aplicado": True,
                "rc": 0,
            }
        ]
    else:
        rows = [
            {
                "ts": (ahora - dt.timedelta(hours=60)).isoformat(),
                "aplicado": True,
                "rc": 0,
            },
            {
                "ts": (ahora - dt.timedelta(hours=1)).isoformat(),
                "aplicado": False,
                "rc": 0,
            },
        ]
    book.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    found = module.avisos(
        git_common,
        ahora,
        data / "worktrees" / "barridos.jsonl",
        data / "worktrees" / "borradores.jsonl",
    )
    actual = [(key, level) for key, level, _text in found if key == "archivo-opencode"]
    expected = [] if caso == "h47" else [("archivo-opencode", "AVISO")]
    assert actual == expected, f"s-13 {caso}: aviso"
