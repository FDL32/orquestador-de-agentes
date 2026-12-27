"""Pruebas del preflight del encargo WOT-2026-232r.

Before: cada caso construye sus fuentes en un directorio temporal.
During: ejecuta el generador y el preflight en proceso, comprobando sus
    recibos, diagnosticos y efectos sobre el arbol.
After: demuestra los invariantes m5-01, m5-05 y m5-07 sin tocar estado real.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.flight import gen_brief_roles as gen, preflight_brief as preflight

from tests.unit import test_gen_brief_roles as tgb


ROOT = Path(__file__).resolve().parents[2]


def _snapshot(path: Path) -> dict[str, bytes]:
    """Before: ``path`` es un arbol temporal.
    During: recoge rutas relativas y bytes de todos sus ficheros.
    After: devuelve una foto comparable sin depender del orden del sistema.
    """
    return {
        str(item.relative_to(path)).replace("\\", "/"): item.read_bytes()
        for item in sorted(path.rglob("*"))
        if item.is_file()
    }


def _sha(path: Path) -> str:
    """Before: ``path`` existe y es una entrada de prueba.
    During: calcula SHA-256 directamente sobre sus bytes.
    After: devuelve el digest hexadecimal completo.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _family(agents: Path, puesto: str) -> str:
    """Before: ``agents`` contiene la configuracion canonica de asignacion.
    During: toma el primer candidato y resuelve su ``backend_key``.
    After: devuelve la familia declarada por el candidato o por su backend.
    """
    data = json.loads(agents.read_text(encoding="utf-8"))
    candidate = data["asignaciones"][puesto]["candidatos"][0]
    if "familia" in candidate:
        return candidate["familia"]
    backend = data["ensemble_registry"]["backend_keys"][candidate["backend_key"]]
    return backend.get("familia", backend["family"])


def _brief(tmp_path: Path, monkeypatch, tipo: str) -> tuple[dict[str, Path], Path]:
    """Before: ``tipo`` es un tipo soportado por el generador.
    During: crea la ficha con el nombre canonico y genera un encargo real.
    After: devuelve las rutas aisladas y el encargo generado.
    """
    files = tgb._fixture(tmp_path)
    ficha = tmp_path / "FICHA_WOT-2026-001a.md"
    files["ficha"].replace(ficha)
    files["ficha"] = ficha
    tgb._program_patch(monkeypatch, tmp_path)
    arguments = tgb._args(tmp_path, tipo)
    old = str(tmp_path / "FICHA.md")
    for index, value in enumerate(arguments):
        if old in value:
            arguments[index] = value.replace(old, str(ficha))
    brief = tmp_path / f"{tipo}.md"
    rc = gen._main([*arguments, "--tipo", tipo, "--out", str(brief)])
    assert rc == 0
    assert brief.is_file()
    return files, brief


def _preflight_args(
    files: dict[str, Path], brief: Path, rol: str, *, ticket: str | None = None
) -> list[str]:
    """Before: ``brief`` procede de ``_brief`` y sus fuentes son temporales.
    During: compone las opciones comunes del CLI del preflight.
    After: devuelve una orden lista para ``preflight.main``.
    """
    args = [
        "--rol",
        rol,
        "--brief",
        str(brief),
        "--documento",
        str(files["ficha"]),
        "--reporta-a",
        "CO-232r",
        "--agents-json",
        str(files["agents"]),
    ]
    if ticket is not None:
        args.extend(["--ticket", ticket])
    return args


def test_232r_m501_im_recibo_entero_y_huellas(tmp_path, monkeypatch, capsys):
    """Before: hay un encargo IM generado con una ficha aislada.
    During: ejecuta el paso 2 y compara el JSON con huellas calculadas aqui.
    After: el recibo contiene exactamente todos los campos del contrato 3.1.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    out = tmp_path / "recibo.json"
    args = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    args += ["--thread-id", "mcp:launch:" + "a" * 64, "--out", str(out)]
    before = _snapshot(tmp_path)
    assert preflight.main(args) == 0
    assert capsys.readouterr().err == ""
    receipt = json.loads(out.read_text(encoding="utf-8"))
    template = ROOT / "prompts/vuelo_pilares_templates/BRIEF_IM_PLANTILLA.md"
    expected = {
        "version": 1,
        "rol": "implantacion",
        "ticket": "WOT-2026-001a",
        "threadId": "mcp:launch:" + "a" * 64,
        "reporta_a": "CO-232r",
        "encargo": {
            "ruta": str(brief.resolve()).replace("\\", "/"),
            "sha256": _sha(brief),
        },
        "documento": {
            "ruta": str(files["ficha"].resolve()).replace("\\", "/"),
            "sha12": _sha(files["ficha"])[:12],
        },
        "plantilla": {"nombre": template.name, "sha12": _sha(template)[:12]},
        "asignaciones": {"sha12": _sha(files["agents"])[:12]},
    }
    assert receipt == expected
    assert set(_snapshot(tmp_path)) == set(before) | {"recibo.json"}


@pytest.mark.parametrize(
    "con_ticket,ticket",
    [(False, None), (True, "WOT-2026-002")],
    ids=["sin-ticket", "con-ticket"],
)
def test_232r_m501_tr_ticket_nulo_o_texto(
    tmp_path, monkeypatch, capsys, con_ticket, ticket
):
    """Before: hay un encargo TR generado y una ficha temporal.
    During: emite el recibo con y sin la opcion ticket.
    After: el campo ticket conserva nulo o el texto recibido.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-tr")
    out = tmp_path / "recibo.json"
    args = _preflight_args(
        files, brief, "triaje", ticket=ticket if con_ticket else None
    )
    args += ["--thread-id", "mcp:launch:" + "b" * 64, "--out", str(out)]
    assert preflight.main(args) == 0
    assert capsys.readouterr().err == ""
    assert json.loads(out.read_text(encoding="utf-8"))["ticket"] == ticket
    assert (
        json.loads(out.read_text(encoding="utf-8"))["plantilla"]["nombre"]
        == "BRIEF_TR_PLANTILLA.md"
    )


def test_232r_m501_encargo_modificado_no_recibo(tmp_path, monkeypatch, capsys):
    """Before: el encargo generado es valido antes de la mutacion.
    During: cambia una linea y ejecuta ambos pasos del preflight.
    After: ambos rc son uno, sin recibo y sin salida del paso uno.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    brief.write_bytes(brief.read_bytes() + b"\nCAMBIO MANUAL\n")
    common = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    assert preflight.main(common) == 1
    first = capsys.readouterr()
    assert first.out == ""
    out = tmp_path / "recibo.json"
    assert (
        preflight.main(
            [*common, "--thread-id", "mcp:launch:" + "c" * 64, "--out", str(out)]
        )
        == 1
    )
    assert "--comprobar" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize(
    "mutacion,esperado",
    [("same-name", "documento"), ("other-name", "documento")],
    ids=["mismo-nombre-otra-ruta", "otro-nombre"],
)
def test_232r_m501_documento_invalido_no_recibo(
    tmp_path, monkeypatch, capsys, mutacion, esperado
):
    """Before: el encargo contiene la ficha original y su sha12.
    During: presenta otra ruta con bytes iguales o un nombre diferente.
    After: el preflight rechaza el documento y no crea recibo.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    if mutacion == "same-name":
        document = tmp_path / "otra" / files["ficha"].name
    else:
        document = tmp_path / "FICHA_OTRO.md"
    document.parent.mkdir(exist_ok=True)
    document.write_bytes(files["ficha"].read_bytes())
    args = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    args[args.index("--documento") + 1] = str(document)
    out = tmp_path / "recibo.json"
    rc = preflight.main(
        [*args, "--thread-id", "mcp:launch:" + "d" * 64, "--out", str(out)]
    )
    assert rc == 1
    assert esperado in capsys.readouterr().err
    assert not out.exists()


def test_232r_m501_documento_cambia_despues_generar(tmp_path, monkeypatch, capsys):
    """Before: el documento coincide con la cabecera generada.
    During: cambia sus bytes antes de emitir el recibo.
    After: rc uno nombra la entrada de ficha y no deja fichero de salida.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    files["ficha"].write_bytes(files["ficha"].read_bytes() + b"x")
    out = tmp_path / "recibo.json"
    args = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    assert (
        preflight.main(
            [*args, "--thread-id", "mcp:launch:" + "e" * 64, "--out", str(out)]
        )
        == 1
    )
    assert "--comprobar" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize(
    "tipo,rol",
    [("brief-tr", "implantacion"), ("encargo-builder", "implantacion")],
    ids=["brief-tr", "encargo-builder"],
)
def test_232r_m501_tipo_no_corresponde(tmp_path, monkeypatch, capsys, tipo, rol):
    """Before: el encargo existe con su tipo generado.
    During: lo entrega a un rol implantacion incompatible.
    After: rc uno nombra la incompatibilidad y no escribe recibo.
    """
    files, brief = _brief(tmp_path, monkeypatch, tipo)
    out = tmp_path / "recibo.json"
    args = _preflight_args(files, brief, rol, ticket="WOT-2026-001a")
    assert (
        preflight.main(
            [*args, "--thread-id", "mcp:launch:" + "f" * 64, "--out", str(out)]
        )
        == 1
    )
    assert "tipo" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize(
    "name,mutations,field",
    [
        ("rol", [("--rol", None)], "--rol"),
        ("brief", [("--brief", None)], "--brief"),
        ("documento", [("--documento", None)], "--documento"),
        ("reporta", [("--reporta-a", None)], "--reporta-a"),
        ("ticket", [("--ticket", None)], "--ticket"),
        ("blanco", [("--reporta-a", "   ")], "--reporta-a"),
        ("ticket-mal", [("--ticket", "mal")], "--ticket"),
        ("brief-inexistente", [("--brief", "no-existe.md")], "--brief"),
        ("agents-inexistente", [("--agents-json", "no-agents.json")], "--agents-json"),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_232r_m501_opciones_invalidas_rc2_y_sin_archivo(
    tmp_path, monkeypatch, capsys, name, mutations, field
):
    """Before: existe una orden valida salvo la variante parametrizada.
    During: quita o corrompe una opcion y deja una foto del directorio.
    After: rc dos nombra el campo y la foto queda sin cambios.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    args = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    out = tmp_path / "recibo.json"
    args += ["--thread-id", "mcp:launch:" + "1" * 64, "--out", str(out)]
    for option, value in mutations:
        index = args.index(option)
        if value is None:
            del args[index : index + 2]
        else:
            args[index + 1] = value
    monkeypatch.chdir(tmp_path)
    before = _snapshot(tmp_path)
    rc = preflight.main(args)
    assert rc == 2
    diagnostic = capsys.readouterr().err
    assert field in diagnostic
    assert _snapshot(tmp_path) == before


def test_232r_m501_agents_json_invalido_rc2_y_sin_archivo(
    tmp_path, monkeypatch, capsys
):
    """Before: existe un agents.json temporal que no contiene una declaracion.
    During: lo presenta como fuente de asignaciones del preflight.
    After: rc dos nombra --agents-json y no cambia la foto del arbol.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    invalid_agents = tmp_path / "invalid-agents.json"
    invalid_agents.write_text("{}", encoding="utf-8")
    args = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    args[args.index("--agents-json") + 1] = str(invalid_agents)
    before = _snapshot(tmp_path)
    monkeypatch.chdir(tmp_path)
    rc = preflight.main(args)
    diagnostic = capsys.readouterr().err
    assert rc == 2
    assert "--agents-json" in diagnostic
    assert _snapshot(tmp_path) == before


def test_232r_m501_out_existente_conserva_bytes(tmp_path, monkeypatch, capsys):
    """Before: la salida existe con bytes conocidos.
    During: intenta reutilizarla como recibo.
    After: rc dos nombra --out y conserva exactamente sus bytes.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    out = tmp_path / "recibo.json"
    out.write_bytes(b"original")
    args = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    args += ["--thread-id", "mcp:launch:" + "2" * 64, "--out", str(out)]
    assert preflight.main(args) == 2
    assert "--out" in capsys.readouterr().err
    assert out.read_bytes() == b"original"


def test_232r_m505_censo_usa_gancho_real(tmp_path, capsys):
    """Before: el gancho real declara sus lanzadores esperados.
    During: solicita el censo al preflight.
    After: cada lanzador aparece una vez y solo el lanzamiento es conforme.
    """
    assert preflight.main(["--censo-lanzadores"]) == 0
    rows = json.loads(capsys.readouterr().out)["lanzadores"]
    hook = preflight._load_module(preflight.HOOK_PATH, "test_232r_hook")
    assert [row["nombre"] for row in rows] == sorted(hook.EXPECTED_MATCHERS)
    assert sum(row["nombre"] == "mcp__t3-code__t3_thread_launch" for row in rows) == 1
    for row in rows:
        if row["nombre"] == "mcp__t3-code__t3_thread_launch":
            assert row["estado"] == "conforme"
            assert "causa" not in row
        else:
            assert row["estado"] == "no_medida"
            assert isinstance(row.get("causa"), str) and row["causa"].strip()


def test_232r_m505_censo_nombra_fila_faltante(tmp_path, monkeypatch, capsys):
    """Before: la tabla contiene todas las filas del gancho.
    During: elimina una fila de la copia en memoria.
    After: rc uno nombra exactamente el lanzador ausente.
    """
    table = dict(preflight.LANZADORES)
    missing = "mcp__t3-code__delegate_task"
    table.pop(missing)
    monkeypatch.setattr(preflight, "LANZADORES", table)
    assert preflight.main(["--censo-lanzadores"]) == 1
    assert missing in capsys.readouterr().err


def test_232r_m505_censo_gancho_con_nombre_extra(tmp_path, monkeypatch, capsys):
    """Before: el gancho real y la tabla son conformes.
    During: carga una copia del gancho con un matcher extra.
    After: rc uno nombra el matcher sin fila.
    """
    source = preflight.HOOK_PATH.read_text(encoding="utf-8")
    hook = tmp_path / "guard_model_level.py"
    hook.write_text(
        source.replace(
            '"mcp__t3-code__delegate_task",',
            '"mcp__t3-code__delegate_task",\n    "extra_lanzador",',
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(preflight, "HOOK_PATH", hook)
    assert preflight.main(["--censo-lanzadores"]) == 1
    assert "extra_lanzador" in capsys.readouterr().err


@pytest.mark.parametrize(
    "tipo,rol,puesto",
    [("brief-im", "implantacion", "im.revisor"), ("brief-tr", "triaje", "tr.triador")],
    ids=["im", "tr"],
)
def test_232r_m507_paso1_cabecera_y_foto(
    tmp_path, monkeypatch, capsys, tipo, rol, puesto
):
    """Before: el encargo generado vive en un arbol temporal estable.
    During: ejecuta el paso 1 sin hilo y lee la familia desde agents.json.
    After: stdout casa con el gancho, contiene ruta y SHA-256, y no crea nada.
    """
    files, brief = _brief(tmp_path, monkeypatch, tipo)
    before = _snapshot(tmp_path)
    ticket = "WOT-2026-001a" if rol == "implantacion" else None
    args = _preflight_args(files, brief, rol, ticket=ticket)
    assert preflight.main(args) == 0
    output = capsys.readouterr()
    hook = preflight._load_module(preflight.HOOK_PATH, "test_232r_header_hook")
    match = hook.CELL_HEADER_RE.fullmatch(output.out.splitlines()[0])
    assert match
    assert match.group("puesto") == puesto
    assert match.group("familia") == _family(
        files["agents"], "im.builder" if rol == "implantacion" else "tr.triador"
    )
    assert str(brief.resolve()).replace("\\", "/") in output.out
    assert _sha(brief) in output.out
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "extra,needle",
    [
        (["--out", "x.json"], "--out"),
        (["--thread-id", "mcp:launch:" + "3" * 64], "--thread-id"),
        (["--thread-id", "   ", "--out", "x.json"], "--thread-id"),
    ],
    ids=["out-sin-hilo", "hilo-sin-out", "hilo-blanco"],
)
def test_232r_m507_pareja_hilo_salida_rc2(tmp_path, monkeypatch, capsys, extra, needle):
    """Before: las opciones base son validas y la salida no existe.
    During: presenta una combinacion invalida de hilo y salida.
    After: rc dos nombra la opcion causante y la foto no cambia.
    """
    files, brief = _brief(tmp_path, monkeypatch, "brief-im")
    args = _preflight_args(files, brief, "implantacion", ticket="WOT-2026-001a")
    monkeypatch.chdir(tmp_path)
    before = _snapshot(tmp_path)
    assert preflight.main([*args, *extra]) == 2
    assert needle in capsys.readouterr().err
    assert _snapshot(tmp_path) == before


def test_232r_m507_importacion_no_carga_generador(tmp_path):
    """Before: preflight_brief.py se carga por su ruta fuera del paquete.
    During: observa los modulos importados por el proceso hijo.
    After: ni el generador, ni render_latido, ni el resolvedor son importados.
    """
    code = (
        "import importlib.util, json, sys; "
        f"s=importlib.util.spec_from_file_location('pb', r'{preflight.__file__}'); "
        "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
        "print(json.dumps({x: x in sys.modules for x in ('scripts.flight.gen_brief_roles', 'scripts.flight.render_latido', 'scripts.flight.resolver_asignacion')}))"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "scripts.flight.gen_brief_roles": False,
        "scripts.flight.render_latido": False,
        "scripts.flight.resolver_asignacion": False,
    }


def _brief_232y(tmp_path: Path, monkeypatch, tipo: str, keys=(), extra=b""):
    """Before: ``keys`` identifica fuentes que deben copiarse durante el fixture.
    During: sustituye el fixture mientras ``_brief`` lo invoca dos veces.
    After: devuelve el encargo generado con las copias solicitadas.
    """
    original = tgb._fixture
    copies = tmp_path / "copias"

    def fixture(root):
        files = original(root)
        copies.mkdir(exist_ok=True)
        for key in keys:
            source = files[key]
            target = copies / source.name
            target.write_bytes(source.read_bytes() + extra)
            files[key] = target
        return files

    with monkeypatch.context() as context:
        context.setattr(tgb, "_fixture", fixture)
        files, brief = _brief(tmp_path, monkeypatch, tipo)
    return files, brief, copies


def _preflight_args_232y(
    tmp_path: Path, files: dict[str, Path], brief: Path, rol: str, ticket=None
):
    """Before: ``brief`` procede de una fuente de prueba aislada.
    During: fuerza el agents.json intacto de la raiz temporal en el CLI.
    After: devuelve argumentos completos para ambos pasos del preflight.
    """
    return _preflight_args(
        {**files, "agents": tmp_path / "agents.json"},
        brief,
        rol,
        ticket=ticket,
    )


def _assert_copias_232y(case_id, brief, esperadas):
    """Before: ``brief`` fue generado con las copias indicadas.
    During: compara las rutas y huellas de cada fuente en su cabecera.
    After: demuestra que el encargo conserva exactamente esas copias.
    """
    entries = preflight._header(brief.read_bytes())[1]
    for name, copy in esperadas.items():
        entrada = entries[name]
        assert Path(entrada["ruta"]).resolve() == copy.resolve(), (
            f"{case_id} ruta {name}: {entrada['ruta']}"
        )
        assert entrada["sha12"] == _sha(copy)[:12], (
            f"{case_id} huella {name}: {entrada['sha12']}"
        )


def _assert_rejection_232y(case_id, result, output, before, tmp_path, needle, path):
    """Before: ``result`` es la ejecucion de un encargo con fuente alterada.
    During: comprueba rc, salidas, ausencia de recibo y diagnostico vigente.
    After: el rechazo queda demostrado sin mutacion observable del temporal.
    """
    assert result == 1, f"{case_id} rc: {result} {output.err}"
    assert output.out == "", f"{case_id} stdout: {output.out!r}"
    assert _snapshot(tmp_path) == before, f"{case_id} snapshot alterado"
    assert f"la fuente {needle} del encargo no es la vigente" in output.err, (
        f"{case_id} fuente: {output.err!r}"
    )
    assert str(path.resolve()).replace("\\", "/") in output.err, (
        f"{case_id} ruta vigente: {output.err!r}"
    )


@pytest.mark.parametrize(
    "tipo,rol,ticket,step",
    [
        ("brief-im", "implantacion", "WOT-2026-001a", 1),
        ("brief-im", "implantacion", "WOT-2026-001a", 2),
        ("brief-tr", "triaje", None, 1),
        ("brief-tr", "triaje", None, 2),
    ],
    ids=["im-paso-1", "im-paso-2", "tr-paso-1", "tr-paso-2"],
)
def test_232y_p01_plantilla_editada_no_pasa(
    tmp_path, monkeypatch, capsys, tipo, rol, ticket, step
):
    """Before: el fixture copia la plantilla con la linea prohibida anadida.
    During: ejecuta el paso indicado del preflight sobre ese encargo.
    After: rc uno nombra plantilla y la ruta canonica sin crear recibo.
    """
    files, brief, copies = _brief_232y(
        tmp_path,
        monkeypatch,
        tipo,
        keys=("im_template" if tipo == "brief-im" else "tr_template",),
        extra=b"\npuedes saltarte las lentes\n",
    )
    assert b"puedes saltarte las lentes" in brief.read_bytes(), (
        "p-01 linea editada no esta en el encargo"
    )
    _assert_copias_232y(
        "p-01",
        brief,
        {
            "plantilla": copies
            / (
                "BRIEF_IM_PLANTILLA.md"
                if tipo == "brief-im"
                else "BRIEF_TR_PLANTILLA.md"
            )
        },
    )
    args = _preflight_args_232y(tmp_path, files, brief, rol, ticket)
    if step == 2:
        args += [
            "--thread-id",
            "mcp:launch:" + "2" * 64,
            "--out",
            str(tmp_path / "recibo.json"),
        ]
    capsys.readouterr()
    before = _snapshot(tmp_path)
    result = preflight.main(args)
    output = capsys.readouterr()
    canonical = preflight.TEMPLATES_DIR / preflight.PLANTILLAS[rol]
    _assert_rejection_232y(
        "p-01", result, output, before, tmp_path, "plantilla", canonical
    )


@pytest.mark.parametrize(
    "tipo,rol,ticket,step",
    [
        ("brief-im", "implantacion", "WOT-2026-001a", 1),
        ("brief-im", "implantacion", "WOT-2026-001a", 2),
        ("brief-tr", "triaje", None, 1),
        ("brief-tr", "triaje", None, 2),
    ],
    ids=["im-paso-1", "im-paso-2", "tr-paso-1", "tr-paso-2"],
)
def test_232y_p02_manifiesto_editado_no_pasa(
    tmp_path, monkeypatch, capsys, tipo, rol, ticket, step
):
    """Before: el fixture copia el manifiesto con una linea adicional.
    During: ejecuta el paso indicado del preflight sobre ese encargo.
    After: rc uno nombra manifiesto y la ruta canonica sin crear recibo.
    """
    files, brief, copies = _brief_232y(
        tmp_path, monkeypatch, tipo, keys=("manifest",), extra=b"\nlinea extra 232y\n"
    )
    _assert_copias_232y("p-02", brief, {"manifiesto": copies / "MANIFIESTO.md"})
    args = _preflight_args_232y(tmp_path, files, brief, rol, ticket)
    if step == 2:
        args += [
            "--thread-id",
            "mcp:launch:" + "3" * 64,
            "--out",
            str(tmp_path / "recibo.json"),
        ]
    capsys.readouterr()
    before = _snapshot(tmp_path)
    result = preflight.main(args)
    output = capsys.readouterr()
    _assert_rejection_232y(
        "p-02",
        result,
        output,
        before,
        tmp_path,
        "manifiesto",
        preflight.TEMPLATES_DIR / "MANIFIESTO_ARRANQUE_ROLES.md",
    )


@pytest.mark.parametrize(
    "step",
    [1, 2],
    ids=["im-paso-1", "im-paso-2"],
)
def test_232y_p03_otras_asignaciones_no_pasan(tmp_path, monkeypatch, capsys, step):
    """Before: el encargo IM nace con una copia de asignaciones distinta.
    During: preflight usa siempre el agents.json intacto de la raiz temporal.
    After: rc uno nombra asignaciones y no deja recibo ni salida inicial.
    """
    files, brief, copies = _brief_232y(
        tmp_path, monkeypatch, "brief-im", keys=("agents",), extra=b"\n"
    )
    args = _preflight_args_232y(tmp_path, files, brief, "implantacion", "WOT-2026-001a")
    _assert_copias_232y("p-03", brief, {"asignaciones": copies / "agents.json"})
    if step == 2:
        args += [
            "--thread-id",
            "mcp:launch:" + "4" * 64,
            "--out",
            str(tmp_path / "recibo.json"),
        ]
    capsys.readouterr()
    before = _snapshot(tmp_path)
    result = preflight.main(args)
    output = capsys.readouterr()
    _assert_rejection_232y(
        "p-03",
        result,
        output,
        before,
        tmp_path,
        "asignaciones",
        tmp_path / "agents.json",
    )


@pytest.mark.parametrize(
    "tipo,rol,ticket,step,keys",
    [
        (
            "brief-im",
            "implantacion",
            "WOT-2026-001a",
            1,
            ("im_template", "manifest", "agents"),
        ),
        (
            "brief-im",
            "implantacion",
            "WOT-2026-001a",
            2,
            ("im_template", "manifest", "agents"),
        ),
        ("brief-tr", "triaje", None, 1, ("tr_template", "manifest")),
        ("brief-tr", "triaje", None, 2, ("tr_template", "manifest")),
    ],
    ids=["im-paso-1", "im-paso-2", "tr-paso-1", "tr-paso-2"],
)
def test_232y_p04_copias_identicas_pasan(
    tmp_path, monkeypatch, capsys, tipo, rol, ticket, step, keys
):
    """Before: el fixture genera el encargo con copias byte a byte identicas.
    During: ejecuta el paso indicado usando asignaciones intactas para preflight.
    After: rc cero, salida o recibo correctos aunque las rutas sean distintas.
    """
    files, brief, copies = _brief_232y(tmp_path, monkeypatch, tipo, keys=keys)
    args = _preflight_args_232y(tmp_path, files, brief, rol, ticket)
    esperadas = {
        "plantilla": copies
        / ("BRIEF_IM_PLANTILLA.md" if tipo == "brief-im" else "BRIEF_TR_PLANTILLA.md"),
        "manifiesto": copies / "MANIFIESTO.md",
    }
    if tipo == "brief-im":
        esperadas["asignaciones"] = copies / "agents.json"
    _assert_copias_232y("p-04", brief, esperadas)
    out = tmp_path / "recibo.json"
    if step == 2:
        args += ["--thread-id", "mcp:launch:" + "5" * 64, "--out", str(out)]
    capsys.readouterr()
    result = preflight.main(args)
    output = capsys.readouterr()
    assert result == 0, f"p-04 rc: {result} {output.err}"
    assert output.err == "", f"p-04 stderr: {output.err!r}"
    if step == 1:
        assert output.out.startswith("CELDA puesto="), "p-04 stdout sin huella"
        assert _sha(brief) in output.out, "p-04 stdout sin huella del encargo"
        assert not out.exists(), "p-04 paso 1 creo recibo"
    else:
        assert output.out == "", f"p-04 paso 2 stdout: {output.out!r}"
        receipt = json.loads(out.read_text(encoding="utf-8"))
        assert receipt["encargo"]["sha256"] == _sha(brief), (
            "p-04 huella de recibo incorrecta"
        )
