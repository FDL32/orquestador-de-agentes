"""Pruebas de la declaracion y resolucion de asignaciones del vuelo."""

import ast
import contextlib
import copy
import datetime
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "flight"
    / "resolver_asignacion.py"
)


def _load_module():
    """Before: localiza el modulo productivo por ruta. During: lo importa. After: devuelve el modulo."""
    spec = importlib.util.spec_from_file_location(
        "resolver_asignacion_test", MODULE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_module_from(path, name="resolver_asignacion_copy"):
    """Before: path contiene una copia del modulo. During: la importa por ruta. After: devuelve el modulo aislado."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def panel_con_sonnet_200b(document):
    """Before: document es el agents.json real ya cargado.
    During: clona el registro y anade una lente Claude Sonnet 5.6 con paneles
        y papeles explicitos, sin depender de la configuracion viva.
    After: devuelve el documento aislado listo para resolver pruebas WOT-2026-200b.
    """
    result = copy.deepcopy(document)
    registry = result["ensemble_registry"]
    source = copy.deepcopy(registry["backend_keys"]["BA281"])
    source.update(
        {
            "backend": "claude",
            "model": "claude-sonnet-5-6",
            "family": source.get("family", "claude"),
            "lab": source.get("lab", "Anthropic"),
            "niveles": ["medio", "alto"],
            "nivel": "medio",
            "status": "active",
        }
    )
    registry["backend_keys"]["BA_SONNET_200B"] = source
    profiles = result["ensemble_profiles"]
    source_profile = next(
        profile
        for profile in profiles.values()
        if isinstance(profile, dict) and profile.get("backend_key") == "BA281"
    )
    sonnet_profile = copy.deepcopy(source_profile)
    sonnet_profile.update(backend_key="BA_SONNET_200B", model="claude-sonnet-5-6")
    profiles["challenger_claude_sonnet_200b"] = sonnet_profile
    assignments = result["asignaciones"]
    candidates = assignments["lentes_p34"]["candidatos"]
    candidates.insert(
        0,
        {
            "backend_key": "BA_SONNET_200B",
            "orden": {"messageId": "ba810079-4580-489c-adf8-83aa84625a2e"},
        },
    )
    assignments["lentes_p34"]["papeles"]["lector"] = ["BA273", "BA259"]
    assignments["lentes_p34"]["papeles"]["verificador"]["im"] = [
        "BA_SONNET_200B",
        "BA256",
        "BA257",
    ]
    return result


def test_229x_x09_panel_y_codigo():
    """Before: the real declaration and resolver module are loaded.
    During: compares consultation order and assignment contents.
    After: the no-order post is last in both public sequences and analysis has one candidate.
    """
    module = _load_module()
    gancho = _load_module_from(
        MODULE_PATH.parents[2] / ".agent" / "hooks" / "guard_model_level.py",
        "guard_model_level_229x",
    )
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    assignments = document["asignaciones"]
    assert module.PUESTOS_SIN_ORDEN == {gancho.PUESTO_CONSULTA}, (  # noqa: SIM300
        "x-09: unexpected no-order posts"
    )
    assert module.PUESTOS[-1] == gancho.PUESTO_CONSULTA, (
        "x-09: consultation post is not last in PUESTOS"
    )
    assert tuple(assignments)[-1] == gancho.PUESTO_CONSULTA, (
        "x-09: consultation post is not last in assignments"
    )
    assert len(assignments["analisis"]["candidatos"]) == 1, (
        "x-09: analysis candidate count changed"
    )


def test_200b_g01_linea_identifica_modelo_sin_contar_versiones():
    """Before: hay variantes de Sonnet y Opus en formato de transporte.
    During: se comparan por linea canonica, no por texto completo.
    After: las versiones de una linea son iguales y Sonnet/Opus distintos.
    """
    module = _load_module()
    sonnets = ["sonnet", "sonnet-5", "claude-sonnet-5-5", "x/claude-sonnet-5-6"]
    assert all(
        module.relacion_modelos(("claude", left), ("claude", right)) == "mismo"
        for left in sonnets
        for right in sonnets
    )
    assert (
        module.relacion_modelos(("claude", "opus"), ("claude", "claude-opus-5-6"))
        == "mismo"
    )
    assert (
        module.relacion_modelos(("claude", "sonnet"), ("claude", "opus-5-6"))
        == "distinto"
    )


def test_200b_g02_modelo_no_identificable_no_gana_permiso():
    """Before: una familia con tabla recibe nombres invalidos y un rival externo.
    During: se consulta la relacion canonica.
    After: los invalidos son no verificables frente a Claude y distintos frente a Codex.
    """
    module = _load_module()
    for model in (None, "claude-otra-9", "mi-sonnet", "claude-sonnet-x"):
        assert (
            module.relacion_modelos(("claude", model), ("claude", "opus"))
            == "no_verificable"
        )
        assert (
            module.relacion_modelos(("claude", model), ("claude", "sonnet"))
            == "no_verificable"
        )
        assert (
            module.relacion_modelos(("claude", model), ("codex", "gpt-5.6-luna"))
            == "distinto"
        )


def test_200b_g03_familia_sin_tabla_es_un_modelo():
    """Before: deepseek y Codex no tienen tabla de lineas en el resolvedor.
    During: se comparan nombres diferentes dentro de cada familia.
    After: cada familia sin tabla se trata como un unico modelo.
    """
    module = _load_module()
    assert (
        module.relacion_modelos(
            ("deepseek", "nan/deepseek-v4-flash"),
            ("deepseek", "opencode/deepseek-v4.1-flash-free"),
        )
        == "mismo"
    )
    assert (
        module.relacion_modelos(("codex", "gpt-5.6-luna"), ("codex", "otro-transporte"))
        == "mismo"
    )


def test_200b_g04_panel_codex_opus_elige_qwen_y_sonnet():
    """Before: el panel aislado tiene una lente Sonnet adicional.
    During: se resuelve con autor Codex y revisor Opus congelados.
    After: lector es Qwen y verificador es Sonnet.
    """
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    panel = module.resolve_panel_lentes_p34(
        document["asignaciones"],
        document["ensemble_registry"]["backend_keys"],
        "codex",
        "claude",
        celda="im",
        autor_modelo="gpt-5.6-luna",
        revisor_modelo="claude-opus-5-6",
    )
    assert [panel[key]["info"]["model"] for key in ("revision_1", "revision_2")] == [
        "nan/qwen4-35b-a3b",
        "claude-sonnet-5-6",
    ]


def test_200b_g05_revisor_o_autor_sonnet_dejan_deepseek():
    """Before: el panel contiene Qwen, Sonnet y DeepSeek.
    During: se cambia el modelo del revisor o del autor entre casos.
    After: la segunda lente cae a DeepSeek cuando Sonnet choca por modelo.
    """
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    assignments = document["asignaciones"]
    backend_keys = document["ensemble_registry"]["backend_keys"]
    for reviewer_model in (
        "claude-sonnet-5",
        "claude-sonnet-5-5",
        "claude-sonnet-5-6",
    ):
        reviewer_sonnet = module.resolve_panel_lentes_p34(
            assignments,
            backend_keys,
            "codex",
            "claude",
            autor_modelo="gpt-5.6-luna",
            revisor_modelo=reviewer_model,
        )
        assert reviewer_sonnet["revision_2"]["info"]["familia"] == "deepseek"
    author_sonnet = module.resolve_panel_lentes_p34(
        assignments,
        backend_keys,
        "claude",
        "codex",
        autor_modelo="claude-sonnet-5-6",
        revisor_modelo="gpt-5.6-luna",
    )
    assert author_sonnet["revision_2"]["info"]["familia"] == "deepseek"
    family_only_author = module.resolve_panel_lentes_p34(
        assignments,
        backend_keys,
        "claude",
        "codex",
        autor_modelo=None,
        revisor_modelo="gpt-5.6-luna",
    )
    assert family_only_author["revision_2"]["info"]["familia"] == "deepseek"


def test_200b_g06_sin_modelos_conserva_el_panel_historico():
    """Before: la llamada conserva solo familias, como los consumidores antiguos.
    During: resuelve sin argumentos de modelo.
    After: el resultado sigue siendo Qwen y DeepSeek.
    """
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    panel = module.resolve_panel_lentes_p34(
        document["asignaciones"],
        document["ensemble_registry"]["backend_keys"],
        "codex",
        "claude",
    )
    assert [panel[key]["info"]["familia"] for key in ("revision_1", "revision_2")] == [
        "qwen",
        "deepseek",
    ]


def test_200b_g07_la_segunda_lente_debe_aportar_otro_laboratorio():
    """Before: todas las lentes del fixture se fuerzan al laboratorio de la celda.
    During: se resuelve una pareja con Qwen como primera lente.
    After: no existe verificador externo y el resolvedor falla cerrado.
    """
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    backend_keys = document["ensemble_registry"]["backend_keys"]
    for entry in backend_keys.values():
        if isinstance(entry, dict):
            entry["lab"] = "Google"
    backend_keys["BA_SONNET_200B"]["lab"] = "Google"
    with pytest.raises(module.SinCandidatoError):
        module.resolve_panel_lentes_p34(
            document["asignaciones"],
            backend_keys,
            "codex",
            "claude",
            autor_modelo="gpt-5.6-luna",
            revisor_modelo="claude-opus-5-6",
        )


def test_200b_g07b_laboratorio_del_verificador_y_otros_revisores_desconocidos():
    """Comprueba la selección de laboratorio con los papeles reales del panel."""
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    assignments = document["asignaciones"]
    backend_keys = document["ensemble_registry"]["backend_keys"]
    assignments["lentes_p34"]["papeles"]["lector"] = ["BA259"]
    assignments["lentes_p34"]["papeles"]["verificador"]["im"] = [
        "BA_SONNET_200B",
        "BA256",
    ]
    panel = module.resolve_panel_lentes_p34(
        assignments,
        backend_keys,
        "claude",
        "gemini",
        autor_modelo="claude-opus-5-6",
        revisor_modelo="gemini-3.8-flash-high",
    )
    assert panel["revision_1"]["info"]["backend_key"] == "BA259"
    assert panel["revision_2"]["info"]["backend_key"] == "BA256"
    assignments["lentes_p34"]["papeles"]["verificador"]["im"] = ["BA_SONNET_200B"]
    with pytest.raises(module.SinCandidatoError) as error:
        module.resolve_panel_lentes_p34(
            assignments,
            backend_keys,
            "claude",
            "gemini",
            autor_modelo="claude-opus-5-6",
            revisor_modelo="gemini-3.8-flash-high",
        )
    assert any(item.get("motivo") == "laboratorio" for item in error.value.saltados)
    with pytest.raises(module.SinCandidatoError):
        module.resolve_panel_lentes_p34(
            assignments,
            backend_keys,
            "claude",
            "gemini",
            autor_modelo="claude-opus-5-6",
            revisor_modelo="gemini-3.8-flash-high",
            otros_revisores=(("familia-desconocida", "x"),),
        )
    assignments["lentes_p34"]["papeles"]["verificador"]["im"] = [
        "BA_SONNET_200B",
        "BA256",
    ]
    normal = module.resolve_panel_lentes_p34(
        assignments,
        backend_keys,
        "codex",
        "deepseek",
        autor_modelo="gpt-5.6-luna",
        revisor_modelo="nan/deepseek-v4-flash",
        otros_revisores=(),
    )
    assert normal["revision_2"]["info"]["familia"] == "claude"
    for rare in ("claude-rare-9", "claude-sonnet-5-9"):
        with pytest.raises(module.SinCandidatoError) as error:
            module.resolve_panel_lentes_p34(
                assignments,
                backend_keys,
                "codex",
                "deepseek",
                autor_modelo="gpt-5.6-luna",
                revisor_modelo="nan/deepseek-v4-flash",
                otros_revisores=((None, rare),),
            )
        assert all(
            item.get("motivo") in {"familia", "modelo"} for item in error.value.saltados
        )


def _definiciones_de_tabla(root: Path) -> list[Path]:
    """Before: root contiene scripts y hooks Python con posibles menciones.
    During: recorre los modulos y cuenta asignaciones de nivel de modulo a la tabla;
        una anotacion sin valor no asigna nada y no cuenta, y no ve copias dentro
        de funciones, clases o bloques.
    After: devuelve una ruta por definicion, conservando el orden de recorrido.
    """
    hits = []
    files = [*root.glob("scripts/**/*.py"), *root.glob(".agent/**/*.py")]
    for path in files:
        source = path.read_text(encoding="utf-8-sig")
        if "LINEAS_POR_FAMILIA" not in source:
            continue
        tree = ast.parse(source, filename=str(path))
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
                has_definition = any(
                    any(
                        isinstance(node, ast.Name)
                        and node.id == "LINEAS_POR_FAMILIA"
                        and isinstance(node.ctx, ast.Store)
                        for node in ast.walk(target)
                    )
                    for target in targets
                )
            elif isinstance(statement, ast.AnnAssign):
                has_definition = (
                    statement.value is not None
                    and isinstance(statement.target, ast.Name)
                    and statement.target.id == "LINEAS_POR_FAMILIA"
                )
            else:
                has_definition = False
            if has_definition:
                hits.append(path)
    return hits


def test_200b_g19_la_tabla_de_lineas_tiene_un_unico_dueno():
    """Before: la tabla canonica vive en el resolvedor.
    During: se inspeccionan solo las definiciones de nivel de modulo.
    After: solo hay una definicion de LINEAS_POR_FAMILIA.
    """
    hits = _definiciones_de_tabla(MODULE_PATH.parents[2])
    assert hits == [MODULE_PATH]


@pytest.mark.parametrize(
    "ruta, texto, esperadas",
    [
        (None, None, ("scripts/flight/resolver_asignacion.py",)),
        (
            "scripts/otro.py",
            'LINEAS_POR_FAMILIA = {"claude": ()}',
            (
                "scripts/flight/resolver_asignacion.py",
                "scripts/otro.py",
            ),
        ),
        (
            ".agent/hooks/otro.py",
            "LINEAS_POR_FAMILIA: dict = {}",
            (
                "scripts/flight/resolver_asignacion.py",
                ".agent/hooks/otro.py",
            ),
        ),
        (
            "scripts/otro.py",
            "from scripts.flight.resolver_asignacion import LINEAS_POR_FAMILIA\n"
            "\ndef usa():\n"
            "    from scripts.flight.resolver_asignacion import LINEAS_POR_FAMILIA\n"
            "    return LINEAS_POR_FAMILIA\n",
            ("scripts/flight/resolver_asignacion.py",),
        ),
        (
            "scripts/otro.py",
            '# LINEAS_POR_FAMILIA = {}\n"""\nLINEAS_POR_FAMILIA = {}\n"""\n',
            ("scripts/flight/resolver_asignacion.py",),
        ),
        (
            "scripts/flight/resolver_asignacion.py",
            "LINEAS_POR_FAMILIA = {}\nLINEAS_POR_FAMILIA = {}\n",
            (
                "scripts/flight/resolver_asignacion.py",
                "scripts/flight/resolver_asignacion.py",
            ),
        ),
        (
            "scripts/otro.py",
            "LINEAS_POR_FAMILIA, OTRA = {}, 1",
            (
                "scripts/flight/resolver_asignacion.py",
                "scripts/otro.py",
            ),
        ),
        (
            "scripts/otro.py",
            "(OTRA, [*LINEAS_POR_FAMILIA]) = 1, [2]",
            (
                "scripts/flight/resolver_asignacion.py",
                "scripts/otro.py",
            ),
        ),
        (
            "scripts/otro.py",
            "LINEAS_POR_FAMILIA: dict",
            ("scripts/flight/resolver_asignacion.py",),
        ),
        (
            "scripts/otro.py",
            "d = {}\nd[LINEAS_POR_FAMILIA] = 1",
            ("scripts/flight/resolver_asignacion.py",),
        ),
    ],
    ids=[
        "sola",
        "copia_sin_anotar",
        "copia_anotada",
        "import",
        "comentario_y_texto",
        "dos_en_el_mismo",
        "desempaquetado",
        "desempaquetado_anidado",
        "anotacion_sin_valor",
        "indice",
    ],
)
def test_200c_g19_cuenta_definiciones_no_menciones(
    tmp_path, ruta, texto, esperadas
) -> None:
    """Before: hay definiciones y menciones de la tabla en ficheros temporales.
    During: cuenta solo asignaciones de nivel de modulo, incluidas las repetidas.
    After: devuelve exactamente las rutas esperadas por definicion.
    """
    resolver = tmp_path / "scripts" / "flight" / "resolver_asignacion.py"
    resolver.parent.mkdir(parents=True)
    resolver.write_text("LINEAS_POR_FAMILIA = {}\n", encoding="utf-8")
    if ruta is not None:
        extra = tmp_path / ruta
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text(texto, encoding="utf-8")
    hits = _definiciones_de_tabla(tmp_path)
    assert sorted(hits) == sorted(tmp_path / relative for relative in esperadas)


def _valid_uuid(number="f130d0e9-6480-4a2c-adb0-b68fd31b9fc0"):
    """Before: se necesita una orden valida. During: conserva el UUID canonico. After: devuelve el texto."""
    return {"messageId": number}


def test_reserve_receipt_has_closed_motive_rc_and_utc_expiry_metadata(tmp_path):
    module = _load_module()
    result = {
        "cadena": "tr",
        "candidato": {"backend_key": "BA257"},
        "fallidos": ["BA256"],
        "manual": False,
        "orden": _valid_uuid(),
    }
    receipt = module.append_reserve_receipt(
        tmp_path / "receipts.jsonl", result, "gate", puesto="tr.revisor"
    )
    assert receipt["motivo"] == "gate"
    assert receipt["rc"] == 0
    assert receipt["puesto"] == "tr.revisor"
    assert datetime.datetime.fromisoformat(receipt["hora"].replace("Z", "+00:00"))


def test_reserve_receipt_rejects_unknown_motive(tmp_path):
    module = _load_module()
    with pytest.raises(module.AsignacionError):
        module.append_reserve_receipt(
            tmp_path / "receipts.jsonl",
            {
                "cadena": "tr",
                "candidato": {"backend_key": "BA257"},
                "fallidos": [],
                "manual": False,
                "orden": None,
            },
            "texto_libre",
        )


def test_probe_receipt_subcommand_records_evidence_and_validates_ladder(
    tmp_path, capsys
):
    module = _load_module()
    evidence = tmp_path / "probe.json"
    evidence.write_text('{"rc": 0}', encoding="utf-8")
    constancia = tmp_path / "receipts.jsonl"
    assert (
        module.main(
            [
                "recibo",
                "--puesto",
                "im.revisor",
                "--candidato",
                "nan/deepseek-v4-flash",
                "--motivo",
                "caida",
                "--rc",
                "0",
                "--evidencia",
                str(evidence),
                "--constancia",
                str(constancia),
                "--json",
            ]
        )
        == 0
    )
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["rc"] == 0
    assert (
        receipt["evidencia"]["sha256"]
        == module.hashlib.sha256(evidence.read_bytes()).hexdigest()
    )
    assert (
        module.main(
            [
                "recibo",
                "--puesto",
                "im.revisor",
                "--candidato",
                "not-a-real-candidate",
                "--motivo",
                "caida",
                "--rc",
                "0",
                "--evidencia",
                str(evidence),
                "--constancia",
                str(constancia),
            ]
        )
        == 2
    )
    capsys.readouterr()
    assert (
        module.main(
            [
                "recibo",
                "--puesto",
                "im.revisor",
                "--candidato",
                "nan/deepseek-v4-flash",
                "--motivo",
                "caida",
                "--rc",
                "0",
                "--evidencia",
                str(tmp_path / "missing.json"),
                "--constancia",
                str(constancia),
            ]
        )
        == 2
    )


def test_probe_receipt_builder_model_outside_ladder_has_no_receipt(tmp_path):
    module = _load_module()
    agents = tmp_path / "agents.json"
    evidence = tmp_path / "probe.json"
    constancia = tmp_path / "receipts.jsonl"
    evidence.write_text('{"rc": 0}', encoding="utf-8")
    agents.write_text(
        json.dumps(
            {
                "asignaciones": {
                    "im.builder": {"candidatos": [{"backend_key": "BA05"}]}
                },
                "ensemble_registry": {
                    "backend_keys": {
                        "BA05": {
                            "backend": "codex",
                            "model": "gpt-5.6-luna",
                            "family": "codex",
                            "status": "active",
                            "niveles": ["medio", "alto"],
                            "nivel": "alto",
                            "esfuerzo": "alto",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert (
        module.main(
            [
                "recibo",
                "--puesto",
                "im.builder",
                "--candidato",
                "claude-sonnet-5",
                "--motivo",
                "familia_autor",
                "--rc",
                "0",
                "--evidencia",
                str(evidence),
                "--constancia",
                str(constancia),
                "--agents-json",
                str(agents),
            ]
        )
        == 2
    )
    assert not constancia.exists()


def _three_candidate_fixture():
    """Before: no hay fixture de seleccion. During: crea tres candidatos y sus backends. After: devuelve ambos objetos."""
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [
            {"backend_key": "C1"},
            {"backend_key": "C2"},
            {"backend_key": "C3"},
        ],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": _valid_uuid(),
    }
    backends = {
        "C1": _backend("C1", "f1", "medio", model="m1"),
        "C2": _backend("C2", "f2", "medio", model="m2"),
        "C3": _backend("C3", "f2", "premium", model="m3"),
    }
    return module, assignments, backends


def _backend(
    key,
    family,
    level="base",
    effort="maximo",
    model=None,
    backend="kilo",
    status="active",
):
    """Before: recibe los datos minimos de un backend. During: construye su entrada. After: devuelve un registro."""
    return {
        "backend": backend,
        "model": model or f"{family}-model",
        "family": family,
        "nivel": level,
        "niveles": [level],
        "esfuerzo": effort,
        "status": status,
    }


def _declaration():
    """Before: no requiere estado externo. During: construye una declaracion minima valida. After: devuelve asignaciones."""
    module = _load_module()
    refuge = [{"backend_key": "BA05", "cuenta": "codex"}]
    return {
        puesto: {
            "candidatos": [{"backend_key": "BA05"}],
            "nivel": "medio",
            "refugio": refuge,
            "orden": {"messageId": None},
        }
        for puesto in module.PUESTOS
    }


def test_cli_pool_lists_all_candidates_in_order_and_marks_selected(capsys, monkeypatch):
    """Before: el panel tiene tres candidatos. During: pide el pool al CLI. After: conserva orden y marca un elegido."""
    module, assignments, backends = _three_candidate_fixture()
    monkeypatch.setattr(
        module,
        "load_declaration",
        lambda _path: ({"ensemble_registry": {"backend_keys": backends}}, assignments),
    )

    assert module.main(["co", "--pool"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert [line.split(":", 1)[0] for line in lines[1:]] == ["C1", "C2", "C3"]
    assert sum("elegido" in line for line in lines[1:]) == 1
    assert module.main(["co"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1


def test_cli_pool_reports_excluded_family_reason(capsys, monkeypatch):
    """Before: C1 pertenece a una familia excluida. During: imprime el pool. After: conserva el motivo familia."""
    module, assignments, backends = _three_candidate_fixture()
    monkeypatch.setattr(
        module,
        "load_declaration",
        lambda _path: ({"ensemble_registry": {"backend_keys": backends}}, assignments),
    )

    assert module.main(["co", "--pool", "--excluir-familia", "f1"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any("C1" in line and "familia" in line for line in lines)


def test_cli_pool_json_is_additive_and_default_is_unchanged(capsys, monkeypatch):
    """Before: la resolución normal selecciona C1. During: compara JSON con y sin pool. After: solo el flag añade pool."""
    module, assignments, backends = _three_candidate_fixture()
    monkeypatch.setattr(
        module,
        "load_declaration",
        lambda _path: ({"ensemble_registry": {"backend_keys": backends}}, assignments),
    )

    assert module.main(["co", "--json"]) == 0
    default_payload = json.loads(capsys.readouterr().out)
    assert module.main(["co", "--json", "--pool"]) == 0
    pool_payload = json.loads(capsys.readouterr().out)
    assert pool_payload["candidato"] == default_payload["candidato"]
    assert set(pool_payload) == set(default_payload) | {"pool"}
    assert [item["candidato"] for item in pool_payload["pool"]] == [
        candidate["backend_key"] for candidate in assignments["co"]["candidatos"]
    ]


def test_load_declaration_requires_all_posts(tmp_path):
    """Before: falta un puesto. During: carga la declaracion. After: falla de forma cerrada."""
    module = _load_module()
    data = {"asignaciones": _declaration()}
    data["asignaciones"].pop(module.PUESTOS[-1])
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(module.AsignacionError):
        module.load_declaration(path)


@pytest.mark.parametrize(
    "instance_id, account",
    [("claudeAgent", "alvarovans"), ("claudeAgent_alvarovans", "brabander")],
)
def test_load_declaration_rejects_incoherent_claude_account(
    tmp_path, instance_id, account
):
    """Before: una sesion Claude puede declarar una cuenta incoherente.

    During: carga una copia con el mapa de cuentas y valida cada candidato.
    After: rechaza el par ``instanceId``/``cuenta`` antes de resolver puestos.
    """
    module = _load_module()
    data = {
        "asignaciones": _declaration(),
        "cuentas_claude": {
            "claudeAgent": "brabander",
            "claudeAgent_alvarovans": "alvarovans",
        },
    }
    data["asignaciones"]["co"]["candidatos"] = [
        {
            "tipo": "t3_session",
            "familia": "claude",
            "nivel": "medio",
            "instanceId": instance_id,
            "model": "claude-sonnet-5",
            "effort": "high",
            "cuenta": account,
        }
    ]
    path = tmp_path / "agents-incoherent.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(module.AsignacionError, match="cuenta"):
        module.load_declaration(path)


def test_load_declaration_rejects_coherent_alvarovans_candidate_for_co(tmp_path):
    """Before: ``co`` puede declarar alvarovans con un par coherente.

    During: carga una declaracion cuyo candidato coincide con ``cuentas_claude``.
    After: rechaza la cuenta prohibida para el puesto ``co``.
    """
    module = _load_module()
    data = {
        "asignaciones": _declaration(),
        "cuentas_claude": {
            "claudeAgent": "brabander",
            "claudeAgent_alvarovans": "alvarovans",
        },
    }
    data["asignaciones"]["co"]["candidatos"] = [
        {
            "tipo": "t3_session",
            "familia": "claude",
            "nivel": "medio",
            "instanceId": "claudeAgent_alvarovans",
            "model": "claude-sonnet-5",
            "effort": "high",
            "cuenta": "alvarovans",
        }
    ]
    path = tmp_path / "agents-co-alvarovans.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(module.AsignacionError, match="alvarovans"):
        module.load_declaration(path)


def test_resolve_skips_exhausted_account_and_keeps_legacy_account_filter():
    """Before: resolve solo conoce un filtro de cuenta exacto.

    During: presenta candidatos Claude preferente y refugio, con y sin saldo.
    After: conserva el orden normal y marca ``cuenta_agotada`` al saltar.
    """
    module = _load_module()
    assignments = _declaration()
    confirmed = _valid_uuid()
    candidates = [
        {
            "tipo": "t3_session",
            "familia": "claude",
            "nivel": "medio",
            "instanceId": "claudeAgent_alvarovans",
            "model": "claude-sonnet-5",
            "effort": "high",
            "cuenta": "alvarovans",
            "orden": confirmed,
        },
        {
            "tipo": "t3_session",
            "familia": "claude",
            "nivel": "medio",
            "instanceId": "claudeAgent",
            "model": "claude-sonnet-5",
            "effort": "high",
            "cuenta": "brabander",
            "orden": confirmed,
        },
    ]
    assignments["im.revisor"] = {
        "candidatos": candidates,
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": confirmed,
    }

    normal = module.resolve(assignments, "im.revisor", {})
    assert normal["candidato"]["instanceId"] == "claudeAgent_alvarovans"

    fallback = module.resolve(
        assignments, "im.revisor", {}, cuentas_agotadas=("alvarovans",)
    )
    assert fallback["candidato"]["instanceId"] == "claudeAgent"
    assert fallback["saltados"] == [
        {"candidato": candidates[0], "motivo": "cuenta_agotada"}
    ]

    assignments["tr.triador"] = {
        "candidatos": candidates,
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": confirmed,
    }
    assignments["tr.escritor"] = assignments["tr.triador"]
    triador_normal = module.resolve(assignments, "tr.triador", {})
    assert triador_normal["candidato"]["instanceId"] == "claudeAgent_alvarovans"

    triador_fallback = module.resolve(
        assignments, "tr.triador", {}, cuentas_agotadas=("alvarovans",)
    )
    assert triador_fallback["candidato"]["instanceId"] == "claudeAgent"
    assert triador_fallback["saltados"] == [
        {"candidato": candidates[0], "motivo": "cuenta_agotada"}
    ]

    assignments["co"]["orden"] = confirmed
    co_result = module.resolve(
        assignments,
        "co",
        {"BA05": _backend("BA05", "codex", "medio")},
    )
    assert co_result["candidato"].get("cuenta") != "alvarovans"


def test_resolve_and_derive_skip_explicit_only_candidates():
    """Before: un candidato premium esta declarado solo para autorizacion explicita.

    During: resuelve el puesto y deriva la cobertura de lentes con ese candidato
    al final de la cascada.
    After: ninguna ruta automatica lo selecciona ni lo publica como elegible.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["co"]["candidatos"] = [
        {"backend_key": "PREMIUM", "auto_select": False, "orden": _valid_uuid()},
        {"backend_key": "FALLBACK"},
    ]
    assignments["co"]["orden"] = _valid_uuid()
    backends = {
        "PREMIUM": _backend(
            "PREMIUM",
            "glm",
            "premium",
            "alto",
            model="opencode-go/glm-5.3",
            backend="opencode",
        ),
        "FALLBACK": _backend(
            "FALLBACK",
            "codex",
            "medio",
            "alto",
            model="gpt-5.6-luna",
            backend="codex",
        ),
    }
    resolved = module.resolve(assignments, "co", backends)
    assert resolved["candidato"]["backend_key"] == "FALLBACK"
    assert resolved["saltados"][0]["motivo"] == "auto_select"

    assignments["lentes_p34"]["candidatos"] = [
        {"backend_key": "PREMIUM", "auto_select": False, "orden": _valid_uuid()},
        {"backend_key": "FALLBACK"},
    ]
    config = {
        "ensemble_registry": {
            "backend_keys": backends,
            "eligible_coverage": {"MANAGER_REVIEW:repo_motor": {}},
        },
        "ensemble_profiles": {
            "premium": {"backend_key": "PREMIUM"},
            "fallback": {"backend_key": "FALLBACK"},
        },
    }
    assert module.derive_eligible(assignments, config) == ["FALLBACK"]


def test_derive_eligible_counts_explicit_manual_lens_without_auto_select():
    """Before: una lente premium manual lleva una orden de cobertura explicita.

    During: deriva la vista con el marcador ``cuenta_como_lente`` y resuelve el
        mismo puesto por la ruta automatica.
    After: la lente entra en cobertura, pero ``resolve`` conserva el salto por
        ``auto_select``.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["lentes_p34"]["candidatos"] = [
        {
            "backend_key": "PREMIUM",
            "auto_select": False,
            "cuenta_como_lente": {"messageId": "0574d35f-e884-4f69-9ced-ee44bc0a9e35"},
            "orden": _valid_uuid(),
        },
        {
            "backend_key": "FALLBACK",
            "orden": _valid_uuid("a130d0e9-6480-4a2c-adb0-b68fd31b9fc0"),
        },
    ]
    backends = {
        "PREMIUM": _backend(
            "PREMIUM",
            "glm",
            "premium",
            "alto",
            model="nan/glm5.3",
            backend="opencode",
        ),
        "FALLBACK": _backend(
            "FALLBACK",
            "codex",
            "medio",
            "alto",
            model="gpt-5.6-luna",
            backend="codex",
        ),
    }
    config = {
        "ensemble_registry": {
            "backend_keys": backends,
            "eligible_coverage": {"MANAGER_REVIEW:repo_motor": {}},
        },
        "ensemble_profiles": {
            "premium": {"backend_key": "PREMIUM"},
            "fallback": {"backend_key": "FALLBACK"},
        },
    }

    assert module.derive_eligible(assignments, config) == ["PREMIUM", "FALLBACK"]
    resolved = module.resolve(assignments, "lentes_p34", backends)
    assert resolved["candidato"]["backend_key"] == "FALLBACK"
    assert resolved["saltados"][0]["motivo"] == "auto_select"


def test_derive_eligible_manual_lens_still_respects_excluded_keys():
    """Before: una lente manual valida esta excluida por la cobertura.

    During: deriva la vista con ``excluded_backend_keys`` incluyendo la lente
        marcada.
    After: la exclusion prevalece y solo queda la alternativa elegible.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["lentes_p34"]["candidatos"] = [
        {
            "backend_key": "PREMIUM",
            "auto_select": False,
            "cuenta_como_lente": {"messageId": "orden-manual"},
        },
        {"backend_key": "FALLBACK"},
    ]
    backends = {
        "PREMIUM": _backend("PREMIUM", "glm", "premium"),
        "FALLBACK": _backend("FALLBACK", "codex", "medio"),
    }
    config = {
        "ensemble_registry": {
            "backend_keys": backends,
            "eligible_coverage": {
                "MANAGER_REVIEW:repo_motor": {"excluded_backend_keys": ["PREMIUM"]}
            },
        },
        "ensemble_profiles": {
            "premium": {"backend_key": "PREMIUM"},
            "fallback": {"backend_key": "FALLBACK"},
        },
    }

    assert module.derive_eligible(assignments, config) == ["FALLBACK"]


@pytest.mark.parametrize(
    "marker",
    [None, {}, {"messageId": ""}, {"messageId": 123}],
)
def test_derive_eligible_rejects_malformed_manual_lens_marker(marker):
    """Before: el campo de cobertura manual esta presente pero mal formado.

    During: intenta derivar la vista sobre una lente registrada con el marcador
        corrupto.
    After: falla cerrado con ``AsignacionError`` antes de publicar cobertura.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["lentes_p34"]["candidatos"] = [
        {"backend_key": "PREMIUM", "cuenta_como_lente": marker}
    ]
    backends = {"PREMIUM": _backend("PREMIUM", "glm", "premium")}
    config = {
        "ensemble_registry": {
            "backend_keys": backends,
            "eligible_coverage": {"MANAGER_REVIEW:repo_motor": {}},
        },
        "ensemble_profiles": {"premium": {"backend_key": "PREMIUM"}},
    }

    with pytest.raises(module.AsignacionError, match="cuenta_como_lente"):
        module.derive_eligible(assignments, config)


def test_subtree_hash_is_canonical_and_short_hash_is_prefix():
    """Before: hay una declaracion estable. During: calcula ambos hashes. After: el corto es prefijo exacto."""
    module = _load_module()
    assignments = _declaration()
    assert len(module.subtree_hash(assignments)) == 64
    assert module.short_hash(assignments) == module.subtree_hash(assignments)[:16]


def test_candidate_info_resolves_backend_and_t3_session():
    """Before: existen ambos tipos de candidato. During: normaliza sus metadatos. After: conserva lanzamiento y niveles."""
    module = _load_module()
    backends = {
        "BA05": _backend("BA05", "codex", "medio", "alto", "gpt-5.6-luna", "codex")
    }
    backend_info = module.candidate_info({"backend_key": "BA05"}, backends)
    session_info = module.candidate_info(
        {
            "tipo": "t3_session",
            "familia": "gemini",
            "nivel": "medio",
            "instanceId": "antigravity",
            "model": "gemini-3.8-flash-high",
            "effort": "high",
        },
        backends,
    )
    assert backend_info["familia"] == "codex"
    assert backend_info["niveles"] == ["medio"]
    assert backend_info["lanzamiento"]["backend_key"] == "BA05"
    assert backend_info["status"] == "active"
    assert session_info["lanzamiento"]["instanceId"] == "antigravity"
    assert session_info["niveles"] == ["medio"]
    assert session_info["status"] is None


def _model_launch_options_fixture():
    """Before: WOT-2026-390a necesita un snapshot offline aislado. During: lo construye con los proveedores de la ficha. After: devuelve un dict independiente del fichero real."""
    return {
        "schema_version": 1,
        "measured_at": "2026-12-10T23:09:05Z",
        "source": "orchestrator_capabilities",
        "stale_after_days": 30,
        "entries": {
            "opencode": {
                "nan/gemma4": {
                    "option_id": "variant",
                    "values": ["none", "low", "medium", "high", "max"],
                },
                "nan/mimo-v2.6-flash": {
                    "option_id": "variant",
                    "values": ["low", "medium", "high"],
                },
                "nan/qwen4-35b-a3b": {"option_id": None, "values": []},
                "nan/deepseek-v4-flash": {
                    "option_id": "variant",
                    "values": [
                        "none",
                        "minimal",
                        "low",
                        "medium",
                        "high",
                        "xhigh",
                        "max",
                    ],
                },
            },
            "kilo": {
                "nan/deepseek-v4-flash": {
                    "option_id": "effort",
                    "values": [
                        "none",
                        "minimal",
                        "low",
                        "medium",
                        "high",
                        "xhigh",
                        "max",
                    ],
                },
            },
        },
    }


def test_derive_effort_option_a01_gemma4_maximo_elige_variant_max():
    """Before: Gemma4 con esfuerzo de registro maximo. During: el snapshot mide hasta max. After: emite variant=max (DoD a-01)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    result = module.derive_effort_option(
        "maximo", "opencode", "nan/gemma4", snapshot=snapshot
    )
    assert result == {"estado": "fijable", "id": "variant", "value": "max"}


def test_mutation_a01_quitar_max_de_la_tabla_cambia_el_valor_emitido():
    """Before: control positivo de a-01. During: la tabla deja de medir max. After: el valor emitido baja a high, nunca max."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    snapshot["entries"]["opencode"]["nan/gemma4"]["values"] = [
        "none",
        "low",
        "medium",
        "high",
    ]
    result = module.derive_effort_option(
        "maximo", "opencode", "nan/gemma4", snapshot=snapshot
    )
    assert result == {"estado": "fijable", "id": "variant", "value": "high"}


def test_derive_effort_option_a02_mimo_maximo_baja_a_high_sin_max_medido():
    """Before: MiMo con esfuerzo maximo. During: el snapshot no mide max para MiMo. After: emite variant=high, el valor inferior medido (DoD a-02)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    result = module.derive_effort_option(
        "maximo", "opencode", "nan/mimo-v2.6-flash", snapshot=snapshot
    )
    assert result == {"estado": "fijable", "id": "variant", "value": "high"}


def test_mutation_a02_devolver_siempre_max_difiere_de_la_implementacion_real():
    """Before: control positivo de a-02. During: un mutante que siempre devuelve max. After: discrepa del resultado real para MiMo, que no mide max."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    real = module.derive_effort_option(
        "maximo", "opencode", "nan/mimo-v2.6-flash", snapshot=snapshot
    )
    mutante_siempre_max = {"estado": "fijable", "id": "variant", "value": "max"}
    assert real != mutante_siempre_max
    assert real["value"] == "high"


def test_derive_effort_option_a03_qwen4_sin_opcion_declara_no_fijable():
    """Before: Qwen4 no declara option_id en el snapshot. During: se resuelve sin opcion de esfuerzo. After: esfuerzo_no_fijable y 0 claves id/value (DoD a-03)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    result = module.derive_effort_option(
        "maximo", "opencode", "nan/qwen4-35b-a3b", snapshot=snapshot
    )
    assert result["estado"] == "esfuerzo_no_fijable"
    assert "id" not in result
    assert "value" not in result


def test_mutation_a03_anadir_variant_artificial_a_qwen4_cambia_el_estado():
    """Before: control positivo de a-03. During: se anade artificialmente una opcion a Qwen4. After: el estado pasa a fijable, prueba de que la ausencia real es lo que producia no_fijable."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    snapshot["entries"]["opencode"]["nan/qwen4-35b-a3b"] = {
        "option_id": "variant",
        "values": ["max"],
    }
    result = module.derive_effort_option(
        "maximo", "opencode", "nan/qwen4-35b-a3b", snapshot=snapshot
    )
    assert result["estado"] == "fijable"


def test_derive_effort_option_a04_modelo_ausente_declara_no_medido():
    """Before: el modelo no tiene entrada en el snapshot. During: se busca sin encontrarla. After: esfuerzo_no_medido con motivo (DoD a-04, caso 1)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    result = module.derive_effort_option(
        "alto", "opencode", "nan/modelo-inexistente", snapshot=snapshot
    )
    assert result == {
        "estado": "esfuerzo_no_medido",
        "motivo": "modelo_ausente_del_snapshot",
    }


def test_derive_effort_option_a04_snapshot_caducado_declara_no_medido():
    """Before: el snapshot supera stale_after_days respecto a 'now'. During: se evalua su frescura antes de resolver. After: esfuerzo_no_medido con motivo (DoD a-04, caso 2)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    snapshot["stale_after_days"] = 1
    futuro = datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc)
    result = module.derive_effort_option(
        "maximo", "opencode", "nan/gemma4", snapshot=snapshot, now=futuro
    )
    assert result == {"estado": "esfuerzo_no_medido", "motivo": "snapshot_caducado"}


def test_mutation_a04_valor_por_defecto_en_ausencia_nunca_declara_fijable():
    """Before: control positivo de a-04. During: un modelo ausente y un snapshot caducado. After: ninguno de los dos cae en 'fijable' (un fallback por defecto lo haria)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    ausente = module.derive_effort_option(
        "alto", "opencode", "nan/modelo-inexistente", snapshot=snapshot
    )
    snapshot_caducado = dict(snapshot, stale_after_days=1)
    caducado = module.derive_effort_option(
        "alto",
        "opencode",
        "nan/gemma4",
        snapshot=snapshot_caducado,
        now=datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc),
    )
    assert ausente["estado"] != "fijable"
    assert caducado["estado"] != "fijable"


def test_derive_effort_option_a04_snapshot_ilegible_declara_no_medido():
    """Before: el snapshot no existe o esta corrupto (p.ej. destino sin sync del fichero versionado). During: _load_model_launch_options devuelve None (rama fail-closed que a-04 declaraba pero ningun test ejercitaba). After: esfuerzo_no_medido con motivo snapshot_ilegible (hallazgo de la pasada MiMo WOT-2026-390a)."""
    module = _load_module()
    module._load_model_launch_options = lambda path=module.MODEL_LAUNCH_OPTIONS_PATH: (
        None
    )
    result = module.derive_effort_option(
        "alto", "opencode", "nan/gemma4", snapshot=None
    )
    assert result == {"estado": "esfuerzo_no_medido", "motivo": "snapshot_ilegible"}


@pytest.mark.parametrize(
    "backend,model,registro",
    [
        ("opencode", "nan/gemma4", "maximo"),
        ("opencode", "nan/gemma4", "alto"),
        ("opencode", "nan/gemma4", "medio"),
        ("opencode", "nan/gemma4", "bajo"),
        ("opencode", "nan/mimo-v2.6-flash", "maximo"),
        ("opencode", "nan/mimo-v2.6-flash", "medio"),
        ("opencode", "nan/deepseek-v4-flash", "maximo"),
        ("opencode", "nan/deepseek-v4-flash", "medio"),
        ("kilo", "nan/deepseek-v4-flash", "medio"),
        ("kilo", "nan/deepseek-v4-flash", "maximo"),
    ],
)
def test_derive_effort_option_a05_valor_emitido_pertenece_al_snapshot(
    backend, model, registro
):
    """Before: barrido parametrizado sobre el fixture completo, las 10 combinaciones son fijables por diseno (todas tienen option_id). During: cada resolucion. After: estado SIEMPRE fijable y su valor pertenece a la lista medida de esa entrada (DoD a-05; la guarda 'if fijable' anterior era vacua -- un mutante que colapsara todo a no_fijable la habria dejado pasar en silencio sin afirmar nada; hallazgo de la pasada MiMo WOT-2026-390a)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    result = module.derive_effort_option(registro, backend, model, snapshot=snapshot)
    assert result["estado"] == "fijable"
    assert result["value"] in snapshot["entries"][backend][model]["values"]


def test_mutation_a05_valor_externo_al_snapshot_no_pertenece_a_la_lista():
    """Before: control positivo de a-05. During: se fabrica un valor fuera de la tabla. After: ese valor NUNCA aparece en los valores medidos reales (la implementacion real nunca lo emite)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    result = module.derive_effort_option(
        "maximo", "opencode", "nan/gemma4", snapshot=snapshot
    )
    valor_mutado = "valor-inventado-fuera-de-tabla"
    assert valor_mutado not in snapshot["entries"]["opencode"]["nan/gemma4"]["values"]
    assert result["value"] != valor_mutado


def test_derive_effort_option_a06_deepseek_medio_conserva_medium_en_opencode_y_kilo():
    """Before: DeepSeek con esfuerzo medio en dos proveedores medidos. During: ambos exponen 'medium' en su tabla. After: la opcion efectiva es medium en los dos (DoD a-06)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    opencode_result = module.derive_effort_option(
        "medio", "opencode", "nan/deepseek-v4-flash", snapshot=snapshot
    )
    kilo_result = module.derive_effort_option(
        "medio", "kilo", "nan/deepseek-v4-flash", snapshot=snapshot
    )
    assert opencode_result == {"estado": "fijable", "id": "variant", "value": "medium"}
    assert kilo_result == {"estado": "fijable", "id": "effort", "value": "medium"}


def test_mutation_a06_traducir_medio_a_max_no_ocurre():
    """Before: control positivo de a-06. During: se comprueba el valor real. After: nunca es 'max' para un registro 'medio' (una traduccion incorrecta lo haria)."""
    module = _load_module()
    snapshot = _model_launch_options_fixture()
    result = module.derive_effort_option(
        "medio", "opencode", "nan/deepseek-v4-flash", snapshot=snapshot
    )
    assert result["value"] != "max"


def test_candidate_info_a08_claves_historicas_siguen_presentes_y_el_bloque_es_aditivo():
    """Before: candidate_info ya devolvia lanzamiento con backend_key/backend/model. During: se anade esfuerzo_efectivo como HERMANO de lanzamiento, nunca anidado (check_cell_conformance.py compara lanzamiento por igualdad exacta contra recibos ya emitidos); usa el snapshot REAL con measured_at reescrito a 'ahora' (nunca el reloj de pared real: sin esto, 'esfuerzo_no_fijable' se volveria 'esfuerzo_no_medido' por caducidad el 2027-01-09 sin tocar codigo -- hallazgo de la ronda delta qwen4, WOT-2026-390a, que la primera pasada de este fix dejo sin cubrir). After: lanzamiento queda byte-identico y la nueva clave es aditiva al nivel de info (DoD a-08)."""
    module = _load_module()
    real_snapshot = module._load_model_launch_options()
    assert real_snapshot is not None, (
        "el snapshot real .agent/config/model_launch_options.json no existe o es ilegible"
    )
    module._load_model_launch_options = lambda path=None: {
        **real_snapshot,
        "measured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    backends = {
        "BA273": _backend(
            "BA273", "qwen", "base", "maximo", "nan/qwen4-35b-a3b", "opencode"
        ),
    }
    info = module.candidate_info({"backend_key": "BA273"}, backends)
    assert info["lanzamiento"] == {
        "backend_key": "BA273",
        "backend": "opencode",
        "model": "nan/qwen4-35b-a3b",
    }
    assert "esfuerzo_efectivo" in info
    assert info["esfuerzo_efectivo"]["estado"] == "esfuerzo_no_fijable"


def test_candidate_info_a01_gemma4_integrado_contra_el_snapshot_real_del_repo():
    """Before: candidate_info usa el snapshot REAL (.agent/config/model_launch_options.json), no un fixture. During: resuelve un candidato Gemma4 maximo con measured_at reescrito a 'ahora' (nunca se compara contra el reloj de pared real: MiMo, WOT-2026-390a, caza que medir con measured_at fijo caduca solo el 2027-01-09 sin tocar codigo). After: emite variant=max desde los VALORES reales del fichero versionado (DoD a-01, integracion de extremo a extremo)."""
    module = _load_module()
    real_snapshot = module._load_model_launch_options()
    assert real_snapshot is not None, (
        "el snapshot real .agent/config/model_launch_options.json no existe o es ilegible"
    )
    fresh_snapshot = {
        **real_snapshot,
        "measured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    module._load_model_launch_options = lambda path=None: fresh_snapshot
    backends = {
        "BA259": _backend("BA259", "gemma", "base", "maximo", "nan/gemma4", "opencode"),
    }
    info = module.candidate_info({"backend_key": "BA259"}, backends)
    assert info["esfuerzo_efectivo"] == {
        "estado": "fijable",
        "id": "variant",
        "value": "max",
    }


def test_resolve_applies_filters_in_order_and_reports_skips():
    """Before: los candidatos fallan por familia, nivel y pendiente. During: resuelve el siguiente valido. After: expone motivos."""
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [
            {"backend_key": "BA05"},
            {"backend_key": "BA07", "orden": {"messageId": "not-a-uuid"}},
            {
                "backend_key": "BA09",
                "orden": {"messageId": "f130d0e9-6480-4a2c-adb0-b68fd31b9fc0"},
            },
        ],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": {"messageId": "f130d0e9-6480-4a2c-adb0-b68fd31b9fc0"},
    }
    backends = {
        "BA05": _backend("BA05", "codex", "alto", "alto", "luna", "codex"),
        "BA07": _backend("BA07", "deepseek", "medio"),
        "BA09": _backend("BA09", "gemma", "base"),
    }
    result = module.resolve(assignments, "co", backends, excluir_familias=("codex",))
    assert result["candidato"]["backend_key"] == "BA09"
    assert [
        (item["candidato"]["backend_key"], item["motivo"])
        for item in result["saltados"]
    ] == [
        ("BA05", "familia"),
        ("BA07", "pendiente_confirmacion"),
    ]

    pending = module.resolve(
        assignments, "co", backends, excluir_familias=("codex", "deepseek")
    )
    assert pending["candidato"]["backend_key"] == "BA09"


def test_resolve_no_candidate_carries_skips():
    """Before: todos los candidatos se excluyen. During: intenta resolver. After: la excepcion conserva el diagnostico."""
    module = _load_module()
    assignments = _declaration()
    backends = {"BA05": _backend("BA05", "codex", "medio")}
    with pytest.raises(module.SinCandidatoError) as error:
        module.resolve(assignments, "co", backends, excluir_familias=("codex",))
    assert error.value.saltados[0]["motivo"] == "familia"


def test_resolve_skips_deprecated_key_and_selects_next_active(tmp_path):
    """Before: un candidato deprecated precede a uno active (l-01).

    During: resolve() consulta el registro en vez de ignorar ``status``.
    After: salta el deprecated con motivo estable y resuelve el siguiente.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [{"backend_key": "OLD"}, {"backend_key": "NEW"}],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": _valid_uuid(),
    }
    backends = {
        "OLD": _backend("OLD", "codex", status="deprecated"),
        "NEW": _backend("NEW", "codex"),
    }
    result = module.resolve(assignments, "co", backends)
    assert result["candidato"]["backend_key"] == "NEW"
    assert result["saltados"] == [
        {"candidato": {"backend_key": "OLD"}, "motivo": "status_no_activo"}
    ]


def test_resolve_treats_missing_status_as_not_active(tmp_path):
    """Before: una entrada de registro no declara ``status`` (l-04 generalizada a l-01).

    During: resolve() la trata como no activa, nunca como un OK por omision.
    After: se salta con el mismo motivo estable que un status explicito.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [{"backend_key": "UNDECLARED"}],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": {"messageId": None},
    }
    backends = {
        "UNDECLARED": {
            "backend": "codex",
            "model": "codex-model",
            "family": "codex",
            "nivel": "base",
            "niveles": ["base"],
            "esfuerzo": "maximo",
        }
    }
    with pytest.raises(module.SinCandidatoError) as error:
        module.resolve(assignments, "co", backends)
    assert error.value.saltados[0]["motivo"] == "status_no_activo"


def test_resolve_all_deprecated_raises_with_status_motivo():
    """Before: todos los candidatos de un puesto estan retirados (l-01).

    During: ninguno pasa el filtro de status.
    After: SinCandidatoError expone el motivo estable para cada descarte.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [{"backend_key": "A"}, {"backend_key": "B"}],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": {"messageId": None},
    }
    backends = {
        "A": _backend("A", "codex", status="deprecated"),
        "B": _backend("B", "codex", status="archived"),
    }
    with pytest.raises(module.SinCandidatoError) as error:
        module.resolve(assignments, "co", backends)
    assert [item["motivo"] for item in error.value.saltados] == [
        "status_no_activo",
        "status_no_activo",
    ]


def test_resolve_status_filter_does_not_affect_legacy_name_invocation():
    """Before: un candidato t3_session invoca un perfil legacy por nombre, sin
    clave de registro (l-01, regla legacy no cambia).

    During: resolve() no tiene status que consultar para ese candidato.
    After: se resuelve igual que antes de esta clausula.
    """
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [
            {
                "tipo": "t3_session",
                "familia": "claude",
                "nivel": "medio",
                "instanceId": "claudeAgent",
                "model": "claude-sonnet-5",
                "effort": "high",
            }
        ],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": _valid_uuid(),
    }
    result = module.resolve(assignments, "co", {})
    assert result["candidato"]["instanceId"] == "claudeAgent"
    assert result["saltados"] == []


def test_derive_eligible_uses_profiles_and_exclusions():
    """Before: lentes contiene candidatos elegibles y excluidos. During: deriva la cobertura. After: respeta orden y filtros."""
    module = _load_module()
    assignments = _declaration()
    assignments["lentes_p34"] = {
        "candidatos": [
            {"backend_key": key} for key in ("BA05", "BA07", "BA08", "BA09")
        ],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": {"messageId": None},
    }
    config = {
        "ensemble_registry": {
            "backend_keys": {
                "BA05": _backend("BA05", "codex", "medio"),
                "BA07": _backend("BA07", "deepseek", "medio"),
                "BA08": _backend("BA08", "qwen", "base"),
                "BA09": _backend("BA09", "gemma", "base"),
            },
            "eligible_coverage": {
                "MANAGER_REVIEW:repo_motor": {"excluded_backend_keys": ["BA07"]}
            },
        },
        "ensemble_profiles": {
            "a": {"backend_key": "BA05"},
            "b": {"backend_key": "BA07"},
            "c": {"backend_key": "BA08"},
            "d": {"backend_key": "BA09"},
        },
    }
    assert module.derive_eligible(assignments, config) == ["BA05", "BA08", "BA09"]


def test_derive_role_models_and_assignments_builder():
    """Before: el builder apunta a BA05. During: deriva modelo y backend. After: devuelve los valores del registro."""
    module = _load_module()
    assignments = _declaration()
    assignments["im.builder"]["orden"] = {
        "messageId": "f130d0e9-6480-4a2c-adb0-b68fd31b9fc0"
    }
    backends = {
        "BA05": _backend("BA05", "codex", "medio", "alto", "gpt-5.6-luna", "codex")
    }
    assert module.derive_role_models_builder(assignments, backends) == "gpt-5.6-luna"
    assert module.derive_role_assignments_builder(assignments, backends) == "codex"


def test_normalize_effort_maps_provider_values_to_registry_vocabulary():
    """Before: candidatos pueden usar effort del proveedor. During: normaliza. After: vocabulario estable y valores canonicos intactos."""
    module = _load_module()
    assert module.normalize_effort("high") == "alto"
    assert module.normalize_effort("xhigh") == "maximo"
    assert module.normalize_effort("alto") == "alto"
    assert module.normalize_effort("custom") == "custom"


def test_m10_derived_values_match_real_agents_json_after_apply():
    """Before: la ronda 2 aun no aplica derivados. During: compara contra el agents.json real. After: deja evidencia del pendiente."""
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    backends = document["ensemble_registry"]["backend_keys"]
    expected_model = module.derive_role_models_builder(assignments, backends)
    expected_backend = module.derive_role_assignments_builder(assignments, backends)
    assert document["role_models"]["BUILDER"] == expected_model, (
        "m-10: role_models.BUILDER debe conservar el derivado"
    )
    assert document["role_assignments"]["BUILDER"] == expected_backend, (
        "m-10: esperado rojo en ronda 1; ronda 2 debe aplicar render --apply"
    )


def test_real_agents_json_declares_legacy_cells_note():
    """Before: existe el agents.json del worktree. During: inspecciona celdas._legacy. After: verifica sus punteros de migracion."""
    module = _load_module()
    document = json.loads(module.DEFAULT_AGENTS_JSON.read_text(encoding="utf-8"))
    legacy = document["celdas"]["_legacy"]
    assert isinstance(legacy, str)
    assert "CELLS_CUTOFF" in legacy
    assert "asignaciones" in legacy


def _load_registry_ops(path=None, name="registry_ops_round3"):
    """Before: registry_ops puede cargarse por ruta. During: importa el modulo. After: devuelve su API."""
    path = path or (MODULE_PATH.parents[0] / "registry_ops.py")
    return _load_module_from(path, name)


def _round3_fixture(tmp_path):
    """Before: se necesita un vuelo aislado. During: copia config y crea registry/roster. After: devuelve sus rutas."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    agents = tmp_path / "agents.json"
    source = MODULE_PATH.parents[2] / ".agent" / "config" / "agents.json"
    agents.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"sessions": []}) + "\n", encoding="utf-8")
    roster = tmp_path / "roster.json"
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}) + "\n",
        encoding="utf-8",
    )
    return agents, registry, roster


def _synthetic_agents(tmp_path, module):
    """Before: existe un fixture de agentes. During: anade una entrada sintetica literal y tres candidatos. After: devuelve rutas, candidato y registro aislados."""
    agents, registry, roster = _round3_fixture(tmp_path)
    document = json.loads(agents.read_text(encoding="utf-8"))
    accounts = document["cuentas_claude"]
    instance_id, account = next(
        (instance, value)
        for instance, value in accounts.items()
        if value != "alvarovans"
    )
    backend_key = "BA999"
    entry = {
        "backend": "claude",
        "family": "claude",
        "model": "claude-sintetico",
        "nivel": "base",
        "niveles": ["base"],
        "esfuerzo": "medio",
        "status": "active",
        "canal": "t3_session",
    }
    candidate = {
        "tipo": "t3_session",
        "familia": "claude",
        "nivel": "medio",
        "instanceId": instance_id,
        "model": "claude-sintetico",
        "effort": "high",
        "cuenta": account,
        "registro_backend_key": backend_key,
        "orden": {"messageId": "1a2b3c4d-1111-4111-8111-111111111111"},
    }
    assert candidate["nivel"] not in entry["niveles"]
    for post in ("im.revisor", "tr.triador", "tr.escritor"):
        assert any(
            module.NIVELES.index(item)
            <= module.NIVELES.index(document["asignaciones"][post]["nivel"])
            for item in entry["niveles"]
        )
    assert module.normalize_effort(candidate["effort"]) != entry["esfuerzo"]
    assert candidate["effort"] != entry["esfuerzo"]
    assert module.normalize_effort(candidate["effort"]) != candidate["effort"]
    document["ensemble_registry"]["backend_keys"][backend_key] = entry
    for post in ("im.revisor", "tr.triador", "tr.escritor"):
        document["asignaciones"][post]["candidatos"].insert(
            0, json.loads(json.dumps(candidate))
        )
    agents.write_text(json.dumps(document), encoding="utf-8")
    return agents, registry, roster, candidate, entry


def _declared_level(module, candidate, backend_keys):
    """Before: candidate e info de backend estan disponibles. During: lee la declaracion del candidato. After: devuelve el nivel que debe imprimir la resolucion."""
    if candidate.get("tipo") == "t3_session":
        return candidate["nivel"]
    entry = backend_keys[candidate["backend_key"]]
    levels = entry.get("niveles", [entry["nivel"]])
    return min(levels, key=module.NIVELES.index)


def _declared_cell_effort(module, candidate, backend_keys):
    """Before: candidate e info de backend estan disponibles. During: deriva el esfuerzo de celda sin usar info circular. After: devuelve el esfuerzo normalizado declarado."""
    if candidate.get("tipo") == "t3_session":
        return module.normalize_effort(candidate["effort"])
    entry = backend_keys[candidate["backend_key"]]
    return module.normalize_effort(entry["esfuerzo"])


def _assert_t01_candidate_info(module, assignments, backend_keys):
    """Before: hay una alta sintetica en tres puestos. During: compara declaracion e identidad. After: lanza AssertionError si la rama con clave pisa nivel o esfuerzo."""
    candidate = assignments["im.revisor"]["candidatos"][0]
    info = module.candidate_info(candidate, backend_keys)
    entry = backend_keys[candidate["registro_backend_key"]]
    assert info["esfuerzo"] == candidate["effort"], "t01 esfuerzo declarado"
    assert info["nivel_min"] == candidate["nivel"], "t01 nivel declarado"
    assert info["lanzamiento"]["effort"] == candidate["effort"], (
        "t01 lanzamiento effort declarado"
    )
    for field in ("familia", "model", "backend", "status"):
        key = "family" if field == "familia" else field
        assert info[field] == entry[key], f"t01 identidad de registro: {field}"
    assert info["niveles"] == entry["niveles"], "t01 capacidad del registro"

    backend_info = module.candidate_info(
        {"backend_key": candidate["registro_backend_key"]}, backend_keys
    )
    assert backend_info["esfuerzo"] == entry["esfuerzo"], "t01 control esfuerzo backend"
    assert backend_info["nivel_min"] == entry["nivel"], "t01 control nivel backend"


def _assert_t02_alta_and_cli(module, agents, kind, registry_ops=None):
    """Before: agents contiene el candidato sintetico. During: mide alta y CLI. After: exige esfuerzo y nivel declarados."""
    document = json.loads(agents.read_text(encoding="utf-8"))
    backend_keys = document["ensemble_registry"]["backend_keys"]
    post = "im.revisor" if kind == "im" else "tr.triador"
    candidate = document["asignaciones"][post]["candidatos"][0]
    entry = backend_keys[candidate["registro_backend_key"]]
    expected_effort = module.normalize_effort(candidate["effort"])
    expected_raw_effort = candidate["effort"]
    expected_level = candidate["nivel"]
    registry_ops = registry_ops or _load_registry_ops(
        name=f"registry_ops_t02_{kind}_{id(module)}"
    )
    registry = agents.parent / f"registry-t02-{kind}.json"
    roster = agents.parent / f"roster-t02-{kind}.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    args = _alta_args(
        registry_ops,
        agents,
        registry,
        kind,
        apply=True,
        started=(
            "2026-12-10T10:00:00+01:00" if kind == "tr" else "2026-11-24T10:00:00+01:00"
        ),
    )
    args.extend(["--roster", str(roster)])
    assert registry_ops.main(args) == 0, "t02 alta real debe aplicar"
    saved = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    cell = saved["celda"]
    receipt = saved["celda_asignacion"]
    if kind == "im":
        assert cell["esfuerzo"] == expected_effort, "t02 esfuerzo normalizado de celda"
        assert receipt["resolucion"]["parametros"]["esfuerzo"] == expected_effort, (
            "t02 esfuerzo normalizado de parametros"
        )
        assert (
            receipt["resolucion"]["puestos"]["im.revisor"]["esfuerzo"]
            == expected_raw_effort
        ), "t02 esfuerzo declarado del puesto IM"
        assert cell["esfuerzo"] != entry["esfuerzo"], "t02 celda no usa registro"
    else:
        assert (
            receipt["resolucion"]["puestos"]["tr.triador"]["esfuerzo"]
            == expected_raw_effort
        ), "t02 esfuerzo declarado del triador"
        assert (
            receipt["resolucion"]["puestos"]["tr.escritor"]["esfuerzo"]
            == expected_raw_effort
        ), "t02 esfuerzo declarado del escritor"
        assert receipt["resolucion"]["parametros"] == {}, "t02 parametros TR vacios"
        assert "esfuerzo" not in cell, "t02 celda TR sin esfuerzo"
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert module.main([post, "--agents-json", str(agents), "--json"]) == 0
    payload = json.loads(output.getvalue())
    assert payload["nivel"] == expected_level, "t02 nivel declarado en CLI"
    assert payload["nivel"] != entry["nivel"], "t02 CLI no usa registro"


def _copy_flight_modules(tmp_path, resolver_source, registry_source=None):
    """Before: tmp_path es una carpeta de mutacion. During: copia los tres modulos vecinos. After: devuelve sus rutas."""
    resolver_path = tmp_path / "resolver_asignacion.py"
    checker_path = tmp_path / "check_cell_conformance.py"
    registry_path = tmp_path / "registry_ops.py"
    resolver_path.write_text(resolver_source, encoding="utf-8")
    checker_path.write_text(
        (MODULE_PATH.parents[0] / "check_cell_conformance.py").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    registry_path.write_text(
        registry_source
        or (MODULE_PATH.parents[0] / "registry_ops.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return resolver_path, checker_path, registry_path


def test_t02_alta_and_cli_reflect_declared_effort_and_level(tmp_path):
    """Before: tres puestos usan un registro sintetico contradictorio. During: ejecuta alta IM/TR y CLI. After: celda, recibo y salida reflejan la declaracion."""
    module = _load_module()
    for kind in ("im", "tr"):
        agents, _registry, _roster, _candidate, _entry = _synthetic_agents(
            tmp_path / kind, module
        )
        _assert_t02_alta_and_cli(module, agents, kind)


def test_t02_mutation_cell_must_normalize_declared_effort(tmp_path):
    """Before: la celda debe usar vocabulario de registro. During: compara copia intacta y mutante. After: quitar la normalizacion tumba t-02."""
    module = _load_module()
    agents, _registry, _roster, _candidate, _entry = _synthetic_agents(
        tmp_path / "fixture", module
    )
    source = (MODULE_PATH.parents[0] / "registry_ops.py").read_text(encoding="utf-8")
    needle = (
        '        esfuerzo = resolver.normalize_effort(revisor["info"]["esfuerzo"])\n'
    )
    assert source.count(needle) == 1
    mutant_source = source.replace(
        needle, '        esfuerzo = revisor["info"]["esfuerzo"]\n'
    )
    control_folder = tmp_path / "modules_control"
    mutant_folder = tmp_path / "modules_mutant"
    control_folder.mkdir()
    mutant_folder.mkdir()
    control_resolver, _control_checker, control_registry = _copy_flight_modules(
        control_folder, MODULE_PATH.read_text(encoding="utf-8"), source
    )
    _mutant_resolver, _mutant_checker, mutant_registry = _copy_flight_modules(
        mutant_folder, MODULE_PATH.read_text(encoding="utf-8"), mutant_source
    )
    control = _load_registry_ops(
        control_registry, name="registry_ops_t02_effort_control"
    )
    _assert_t02_alta_and_cli(
        _load_module_from(control_resolver, "resolver_t02_effort_control"),
        agents,
        "im",
        registry_ops=control,
    )
    with pytest.raises(AssertionError, match="t02 esfuerzo normalizado de celda"):
        _assert_t02_alta_and_cli(
            _load_module_from(_mutant_resolver, "resolver_t02_effort_mutant_resolver"),
            agents,
            "im",
            registry_ops=_load_registry_ops(
                mutant_registry, name="registry_ops_t02_effort_mutant"
            ),
        )


def test_t02_mutation_cli_must_print_declared_level(tmp_path):
    """Before: el CLI imprime el nivel declarado. During: sustituye solo la salida del puesto. After: el mutante queda rojo por t-02."""
    module = _load_module()
    agents, _registry, _roster, _candidate, _entry = _synthetic_agents(
        tmp_path / "fixture", module
    )
    source = MODULE_PATH.read_text(encoding="utf-8")
    needle = (
        '        "puesto": result["puesto"],\n'
        '        "candidato": result["candidato"],\n'
        '        "familia": result["info"]["familia"],\n'
        '        "nivel": result["info"]["nivel_min"],\n'
    )
    assert source.count(needle) == 1
    mutant_source = source.replace(
        needle,
        needle.replace(
            '"nivel": result["info"]["nivel_min"]',
            '"nivel": min(result["info"]["niveles"], key=NIVELES.index)',
        ),
    )
    control_folder = tmp_path / "modules_control"
    mutant_folder = tmp_path / "modules_mutant"
    control_folder.mkdir()
    mutant_folder.mkdir()
    resolver_path, _control_checker, _control_registry = _copy_flight_modules(
        control_folder, source
    )
    mutant_path, _mutant_checker, mutant_registry = _copy_flight_modules(
        mutant_folder, mutant_source
    )
    _assert_t02_alta_and_cli(
        _load_module_from(resolver_path, "resolver_t02_level_control"),
        agents,
        "im",
    )
    with pytest.raises(AssertionError, match="t02 nivel declarado en CLI"):
        _assert_t02_alta_and_cli(
            _load_module_from(mutant_path, "resolver_t02_level_mutant"),
            agents,
            "im",
            registry_ops=_load_registry_ops(
                mutant_registry, name="registry_ops_t02_level_mutant"
            ),
        )


def _assert_t05_panel_declares_candidate_values(module, document):
    """Before: document es el panel vivo. During: recorre todos los t3_session. After: cada info conserva esfuerzo y nivel declarados."""
    assignments = document["asignaciones"]
    backend_keys = document["ensemble_registry"]["backend_keys"]
    seen = 0
    for data in assignments.values():
        for candidate in data.get("candidatos", []):
            if candidate.get("tipo") != "t3_session":
                continue
            seen += 1
            info = module.candidate_info(candidate, backend_keys)
            assert info["esfuerzo"] == candidate["effort"], "t05 esfuerzo del panel"
            assert info["nivel_min"] == candidate["nivel"], "t05 nivel del panel"
            assert info["lanzamiento"]["effort"] == candidate["effort"], (
                "t05 lanzamiento del panel"
            )
    assert seen > 0, "t05 debe haber t3_session en el panel"


def _assert_t05_registry_metadata_cannot_override(module, document):
    """Before: document tiene candidatos registrados. During: sustituye metadatos de registro por centinelas. After: la declaracion t3 sigue mandando."""
    assignments = document["asignaciones"]
    backend_keys = document["ensemble_registry"]["backend_keys"]
    for data in assignments.values():
        for candidate in data.get("candidatos", []):
            key = candidate.get("registro_backend_key")
            if candidate.get("tipo") != "t3_session" or not key:
                continue
            isolated = json.loads(json.dumps(backend_keys))
            entry = isolated[key]
            entry["esfuerzo"] = "centinela"
            entry["niveles"] = [
                level for level in module.NIVELES if level != candidate["nivel"]
            ][:1]
            assert entry["niveles"]
            info = module.candidate_info(candidate, isolated)
            assert info["esfuerzo"] == candidate["effort"], "t05 esfuerzo no pisado"
            assert info["nivel_min"] == candidate["nivel"], "t05 nivel no pisado"


def test_t05_real_panel_uses_declared_effort_and_level():
    """Before: existe el agents.json vivo. During: recorre todos los candidatos t3_session. After: la resolucion coincide con sus declaraciones."""
    module = _load_module()
    document, _assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    _assert_t05_panel_declares_candidate_values(module, document)
    _assert_t05_registry_metadata_cannot_override(module, document)


def test_t05_mutation_without_key_must_not_normalize_effort(tmp_path):
    """Before: la rama sin clave conserva effort textual. During: compara copia intacta y mutante. After: normalizarla tumba t-05."""
    module = _load_module()
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = MODULE_PATH.read_text(encoding="utf-8")
    needle = (
        '        "nivel_min": level,\n'
        '        "niveles": [level],\n'
        '        "esfuerzo": effort,\n'
        '        "model": model,\n'
        '        "backend_key": None,\n'
    )
    assert source.count(needle) == 1
    document, _assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    document = json.loads(json.dumps(document))
    instance_id, account = next(
        (instance, value)
        for instance, value in document["cuentas_claude"].items()
        if value != "alvarovans"
    )
    no_key_candidate = {
        "tipo": "t3_session",
        "familia": "claude",
        "nivel": "medio",
        "instanceId": instance_id,
        "model": "claude-sintetico-sin-clave",
        "effort": "high",
        "cuenta": account,
    }
    assert (
        module.normalize_effort(no_key_candidate["effort"])
        != no_key_candidate["effort"]
    )
    document["asignaciones"]["im.revisor"]["candidatos"].insert(0, no_key_candidate)
    control_path = tmp_path / "resolver_asignacion_t05_control.py"
    mutant_path = tmp_path / "resolver_asignacion_t05_mutant.py"
    control_path.write_text(source, encoding="utf-8")
    mutant_path.write_text(
        source.replace(
            needle,
            needle.replace(
                '"esfuerzo": effort', '"esfuerzo": normalize_effort(effort)'
            ),
        ),
        encoding="utf-8",
    )
    _assert_t05_panel_declares_candidate_values(
        _load_module_from(control_path, "resolver_t05_control"), document
    )
    with pytest.raises(AssertionError, match="t05 esfuerzo del panel"):
        _assert_t05_panel_declares_candidate_values(
            _load_module_from(mutant_path, "resolver_t05_mutant"), document
        )


def test_t01_candidate_info_uses_declared_effort_and_level(tmp_path):
    """Before: el registro sintetico contradice al candidato. During: resuelve la rama con clave y el control backend. After: cada fuente conserva su contrato."""
    module = _load_module()
    agents, _registry, _roster, _candidate, _entry = _synthetic_agents(tmp_path, module)
    document = json.loads(agents.read_text(encoding="utf-8"))
    _assert_t01_candidate_info(
        module, document["asignaciones"], document["ensemble_registry"]["backend_keys"]
    )


def test_t01_mutation_registry_levels_cannot_replace_declared_level(tmp_path):
    """Before: una copia del resolvedor puede mutar la capacidad. During: compara copia intacta y mutante. After: solo el mutante cae por t-01."""
    module = _load_module()
    agents, _registry, _roster, _candidate, _entry = _synthetic_agents(
        tmp_path / "fixture", module
    )
    source = MODULE_PATH.read_text(encoding="utf-8")
    needle = (
        '        levels = entry.get("niveles", [entry.get("nivel")])\n'
        "        _require(\n"
        "            isinstance(levels, list)\n"
        "            and levels\n"
        "            and all(item in NIVELES for item in levels),\n"
        '            f"niveles invalidos: {registration_key}",\n'
        "        )\n"
    )
    assert source.count(needle) == 1
    control_path = tmp_path / "resolver_asignacion_t01_control.py"
    control_path.write_text(source, encoding="utf-8")
    mutant_path = tmp_path / "resolver_asignacion_t01_mutant.py"
    mutant_path.write_text(
        source.replace(
            needle,
            needle.replace(
                'levels = entry.get("niveles", [entry.get("nivel")])',
                "levels = [level]",
            ),
        ),
        encoding="utf-8",
    )
    document = json.loads(agents.read_text(encoding="utf-8"))
    backends = document["ensemble_registry"]["backend_keys"]
    assignments = document["asignaciones"]
    _assert_t01_candidate_info(
        _load_module_from(control_path, "resolver_t01_control"), assignments, backends
    )
    with pytest.raises(AssertionError, match="t01 capacidad del registro"):
        _assert_t01_candidate_info(
            _load_module_from(mutant_path, "resolver_t01_mutant_red"),
            assignments,
            backends,
        )


def _alta_args(
    registry_ops,
    agents,
    registry,
    kind,
    apply=False,
    cell=None,
    include_agents=True,
    builder_thread=None,
    order_id="9c01c011-e0c0-414e-87a7-df5b5c02f32c",
    motivo="orden de prueba",
    started="2026-11-24T10:00:00+01:00",
):
    """Before: existe un fixture de alta. During: compone los argumentos productivos. After: devuelve argv."""
    args = [
        "alta",
        "--registry",
        str(registry),
        "--code",
        f"R3-{kind}",
        "--role",
        "implantacion" if kind == "im" else "triaje",
        "--slot",
        kind,
        "--thread-id",
        f"thread-{kind}",
        "--started",
        started,
        "--status",
        "ACTIVE",
        "--by",
        "round3",
        "--reason",
        "test round3",
        "--orden-message-id",
        order_id,
        "--motivo",
        motivo,
        "--celda-de",
        kind,
    ]
    if kind == "im":
        args.extend(["--ticket", "WOT-2026-111a"])
    if include_agents:
        args[3:3] = ["--agents-json", str(agents)]
    if builder_thread is not None:
        args.extend(["--builder-thread-id", builder_thread])
    if cell is not None:
        # Una celda manual no declara autor: el alta exige la pareja explicita.
        legacy_pair = [
            spec["label"]
            for spec in registry_ops._eligible_lens_specs(agents, None)[:2]
        ]
        args.extend(["--celda", json.dumps(cell)])
        args.extend(["--lentes-previstas", json.dumps(legacy_pair)])
    if apply:
        args.append("--apply")
    return args


def _run_hashed_alta(tmp_path, kind, apply=False, agents=None, code_suffix=""):
    """Before: hay un fixture aislado. During: ejecuta alta por main. After: devuelve rc y artefactos."""
    registry_ops = _load_registry_ops(name=f"registry_ops_{kind}_{apply}_{code_suffix}")
    if agents is None:
        agents, registry, roster = _round3_fixture(tmp_path)
    else:
        tmp_path.mkdir(parents=True, exist_ok=True)
        registry = tmp_path / f"registry_{kind}_{code_suffix}.json"
        roster = tmp_path / f"roster_{kind}_{code_suffix}.json"
        registry.write_text(json.dumps({"sessions": []}) + "\n", encoding="utf-8")
        roster.write_text(
            json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
            encoding="utf-8",
        )
    args = _alta_args(registry_ops, agents, registry, kind, apply=apply)
    if apply:
        args.extend(["--roster", str(roster)])
    return registry_ops.main(args), registry, roster


def test_m11_hashed_im_and_tr_alta_freeze_resolved_cells(tmp_path, capsys):
    """Before: agents y registry son fixtures. During: ejecuta dry-run y apply IM/TR. After: celda y recibo siguen la resolucion."""
    registry_ops = _load_registry_ops()
    for kind in ("im", "tr"):
        agents, registry, roster = _round3_fixture(tmp_path / f"fixture_{kind}")
        dry_args = _alta_args(registry_ops, agents, registry, kind)
        assert registry_ops.main(dry_args) == 0
        dry = json.loads(capsys.readouterr().out)
        assert "celda" in dry and "celda_asignacion" in dry
        assert dry["celda_asignacion"]["hash"] == _load_module().short_hash(
            json.loads(agents.read_text(encoding="utf-8"))["asignaciones"]
        )
        apply_args = _alta_args(registry_ops, agents, registry, kind, apply=True)
        apply_args.extend(["--roster", str(roster)])
        assert registry_ops.main(apply_args) == 0
        saved = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
        assert saved["celda"] == dry["celda"]
        assert saved["celda_asignacion"] == dry["celda_asignacion"]
        assert (
            saved["celda_asignacion"]["orden"]["messageId"]
            == "9c01c011-e0c0-414e-87a7-df5b5c02f32c"
        )


def test_m11_celda_de_is_mutually_exclusive_and_manual_cell_warns(tmp_path, capsys):
    """Before: alta acepta ambos modos historicos/nuevos. During: combina flags y usa celda manual. After: rc2 conjunto y aviso legacy aislado."""
    registry_ops = _load_registry_ops()
    agents, registry, _roster = _round3_fixture(tmp_path)
    manual = {
        "builder": "codex gpt-5.6-luna",
        "revisor": "gemini gemini-3.8-flash-high",
        "v1": "codex gpt-5.6-luna",
    }
    both = _alta_args(registry_ops, agents, registry, "im", cell=manual)
    assert registry_ops.main(both) == 2
    capsys.readouterr()
    manual_args = _alta_args(registry_ops, agents, registry, "im", cell=manual)
    for flag in ("--celda-de", "--orden-message-id", "--motivo"):
        index = manual_args.index(flag)
        del manual_args[index : index + 2]
    assert registry_ops.main(manual_args) == 0
    assert "registry_ops: DEPRECADO --celda" in capsys.readouterr().err


def test_celdas_edit_does_not_change_hashed_alta(tmp_path):
    """Before: dos fixtures parten de la misma declaracion. During: muta celdas legacy en uno. After: alta hashed queda identica."""
    base_agents, _, _ = _round3_fixture(tmp_path / "base")
    edited_agents, _, _ = _round3_fixture(tmp_path / "edited")
    edited = json.loads(edited_agents.read_text(encoding="utf-8"))
    edited["celdas"]["im"]["builder"] = {"backend_key": "BA269"}
    edited["celdas"]["im"]["revisor"] = {"backend_key": "BA05"}
    edited["celdas"]["im"]["nivel"] = "premium"
    edited["celdas"]["im"]["esfuerzo"] = "bajo"
    edited["celdas"]["tr"]["triador"] = {"backend_key": "BA05"}
    edited["celdas"]["tr"]["revisor"] = {"backend_key": "BA09"}
    edited_agents.write_text(json.dumps(edited), encoding="utf-8")
    for kind in ("im", "tr"):
        left_rc, left_registry, _ = _run_hashed_alta(
            tmp_path / f"left_{kind}",
            kind,
            apply=True,
            agents=base_agents,
            code_suffix="left",
        )
        right_rc, right_registry, _ = _run_hashed_alta(
            tmp_path / f"right_{kind}",
            kind,
            apply=True,
            agents=edited_agents,
            code_suffix="right",
        )
        assert left_rc == right_rc == 0
        left = json.loads(left_registry.read_text(encoding="utf-8"))["sessions"][0]
        right = json.loads(right_registry.read_text(encoding="utf-8"))["sessions"][0]
        assert left["celda"] == right["celda"]
        assert (
            left["celda_asignacion"]["resolucion"]
            == right["celda_asignacion"]["resolucion"]
        )
        if kind == "im":
            document = json.loads(base_agents.read_text(encoding="utf-8"))
            module = _load_module()
            backend_keys = document["ensemble_registry"]["backend_keys"]
            resolved_candidate = module.resolve(
                document["asignaciones"], "im.revisor", backend_keys
            )["candidato"]
            assert (
                right["celda"]["nivel"]
                == document["asignaciones"]["im.revisor"]["nivel"]
            )
            assert right["celda"]["esfuerzo"] == _declared_cell_effort(
                module, resolved_candidate, backend_keys
            )


def test_mutation_alta_reading_celdas_nivel_changes_cell(tmp_path):
    """Before: la alta debe leer nivel de asignaciones. During: un mutante lo toma de celdas. After: el mutante diverge y el control no."""
    source = (MODULE_PATH.parents[0] / "registry_ops.py").read_text(encoding="utf-8")
    needle = 'nivel = revisor["nivel_puesto"]'
    assert source.count(needle) == 1
    mutant_path = tmp_path / "registry_ops_nivel_mutant.py"
    mutant_path.write_text(
        source.replace(needle, 'nivel = legacy["nivel"]'), encoding="utf-8"
    )
    (tmp_path / "check_cell_conformance.py").write_text(
        (MODULE_PATH.parents[0] / "check_cell_conformance.py").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    (tmp_path / "resolver_asignacion.py").write_text(
        MODULE_PATH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    mutant = _load_module_from(mutant_path, "registry_ops_nivel_mutant")
    _base_agents, _, _ = _round3_fixture(tmp_path / "base")
    edited_agents, _, _ = _round3_fixture(tmp_path / "edited")
    edited = json.loads(edited_agents.read_text(encoding="utf-8"))
    document = json.loads(edited_agents.read_text(encoding="utf-8"))
    declared = document["asignaciones"]["im.revisor"]["nivel"]
    module = _load_module()
    edited["celdas"]["im"]["nivel"] = next(
        level for level in module.NIVELES if level != declared
    )
    edited_agents.write_text(json.dumps(edited), encoding="utf-8")

    def run(module, agents, root):
        root.mkdir(parents=True, exist_ok=True)
        registry = root / "registry.json"
        roster = root / "roster.json"
        registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
        roster.write_text(
            json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
            encoding="utf-8",
        )
        args = _alta_args(module, agents, registry, "im", apply=True)
        args.extend(["--roster", str(roster)])
        assert module.main(args) == 0
        return json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]

    control = run(
        _load_registry_ops(name="registry_ops_nivel_control"),
        edited_agents,
        tmp_path / "control",
    )
    mutant_result = run(mutant, edited_agents, tmp_path / "mutant")
    assert control["celda"]["nivel"] == declared
    assert mutant_result["celda"]["nivel"] == edited["celdas"]["im"]["nivel"]


def test_hashed_alta_default_agents_json_and_resolution_error(tmp_path):
    """Before: --celda-de puede omitir agents. During: usa default y falla cerrado si la fuente es ilegible. After: rc 2 solo ante error real."""
    registry_ops = _load_registry_ops()
    agents, registry, _roster = _round3_fixture(tmp_path)
    args = _alta_args(registry_ops, agents, registry, "im", include_agents=False)
    assert registry_ops.main(args) == 0
    broken = _alta_args(registry_ops, tmp_path / "missing.json", registry, "im")
    assert registry_ops.main(broken) == 2
    parsed = registry_ops._parser().parse_args(broken)
    with pytest.raises(registry_ops.RegistryError) as caught:
        registry_ops._session_for_alta(parsed, {"sessions": []})
    assert caught.value.code == registry_ops.RC_INVALID


def test_hashed_alta_rejects_non_uuid_order_message_id(tmp_path):
    """Before: el orden identifica una orden UUID. During: pasa texto invalido. After: RegistryError rc 2 y mensaje claro."""
    registry_ops = _load_registry_ops()
    agents, registry, _roster = _round3_fixture(tmp_path)
    args = _alta_args(registry_ops, agents, registry, "im", order_id="not-a-uuid")
    parsed = registry_ops._parser().parse_args(args)
    with pytest.raises(registry_ops.RegistryError, match="UUID") as caught:
        registry_ops._session_for_alta(parsed, {"sessions": []})
    assert caught.value.code == registry_ops.RC_INVALID


def test_hashed_builder_thread_id_is_preserved_and_pairing_uses_it(tmp_path):
    """Before: builder hashado puede declarar hilo. During: alta y pairing leen el threadId. After: la sesion es conforme."""
    registry_ops = _load_registry_ops()
    agents, registry, roster = _round3_fixture(tmp_path)
    args = _alta_args(
        registry_ops,
        agents,
        registry,
        "im",
        apply=True,
        builder_thread="thread:delegated-task:builder-r3",
    )
    args.extend(["--roster", str(roster)])
    assert registry_ops.main(args) == 0
    saved = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert saved["celda"]["builder"]["threadId"] == "thread:delegated-task:builder-r3"
    assert saved["celda"]["builder"]["name"]
    assert saved["celda_asignacion"]
    checker = _load_module_from(
        MODULE_PATH.parents[0] / "check_cell_conformance.py", "checker_builder_thread"
    )
    assert checker.check_im([saved], "2026-11-24", agents_json=agents) == 0
    store = tmp_path / "pairing.sqlite"
    connection = sqlite3.connect(store)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT PRIMARY KEY, deleted_at TEXT, payload_json TEXT, "
        "provider_instance_id TEXT)"
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?)",
        (
            "thread:delegated-task:builder-r3",
            None,
            json.dumps(
                {
                    "lineage": {
                        "parentThreadId": saved["threadId"],
                        "relationshipToParent": "subagent",
                    }
                }
            ),
            None,
        ),
    )
    connection.commit()
    connection.close()
    assert checker.check_pairing([saved], "2026-11-24", store) == 0


def test_mutation_manual_celda_accepted_without_warning(tmp_path, capsys):
    """Before: el control real avisa sobre --celda. During: muta una copia para quitar el aviso. After: el caso de aviso deja de pasar."""
    source = (MODULE_PATH.parents[0] / "registry_ops.py").read_text(encoding="utf-8")
    needle = 'print("registry_ops: DEPRECADO --celda", file=sys.stderr)'
    assert source.count(needle) == 1
    mutant_path = tmp_path / "registry_ops_mutant.py"
    mutant_path.write_text(source.replace(needle, "pass"), encoding="utf-8")
    (tmp_path / "check_cell_conformance.py").write_text(
        (MODULE_PATH.parents[0] / "check_cell_conformance.py").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    (tmp_path / "resolver_asignacion.py").write_text(
        MODULE_PATH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    mutant = _load_module_from(mutant_path, "registry_ops_manual_mutant")
    agents, registry, _roster = _round3_fixture(tmp_path / "manual")
    manual = {
        "builder": "codex gpt-5.6-luna",
        "revisor": "gemini gemini-3.8-flash-high",
        "v1": "codex gpt-5.6-luna",
    }
    args = _alta_args(mutant, agents, registry, "im", cell=manual)
    for flag in ("--celda-de", "--orden-message-id", "--motivo"):
        index = args.index(flag)
        del args[index : index + 2]
    assert mutant.main(args) == 0
    assert "DEPRECADO --celda" not in capsys.readouterr().err


def test_m01_real_and_fixture_have_exact_valid_posts():
    """Before: hay declaracion real y fixture. During: se cargan ambas. After: cada puesto cumple el esquema."""
    module = _load_module()
    for path in (module.DEFAULT_AGENTS_JSON, None):
        if path is None:
            document, assignments = {"asignaciones": _declaration()}, _declaration()
        else:
            document, assignments = module.load_declaration(path)
        assert list(assignments) == list(module.PUESTOS)
        for data in assignments.values():
            assert isinstance(data["candidatos"], list) and data["candidatos"]
            assert data["nivel"] in module.NIVELES
            assert isinstance(data["refugio"], list) and data["refugio"]
            assert isinstance(data["orden"], dict) and "messageId" in data["orden"]
        assert isinstance(document["asignaciones"], dict)


def test_mutation_missing_refugio_fails_declaration(tmp_path):
    """Before: existe una copia valida. During: elimina un refugio solo en la copia. After: falla la copia y la original sigue valida."""
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    copy_document = json.loads(json.dumps(document))
    del copy_document["asignaciones"]["co"]["refugio"]
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(copy_document), encoding="utf-8")
    with pytest.raises(module.AsignacionError):
        module.load_declaration(path)
    module.load_declaration(module.DEFAULT_AGENTS_JSON)


def test_m03_excludes_family_before_selecting_next_candidate():
    """Before: tres candidatos ordenados por familia y nivel. During: excluye f1. After: elige c2 y registra solo el descarte familiar."""
    module, assignments, backends = _three_candidate_fixture()
    result = module.resolve(assignments, "co", backends, excluir_familias=("f1",))
    assert result["candidato"] == {"backend_key": "C2"}
    assert result["saltados"] == [
        {"candidato": {"backend_key": "C1"}, "motivo": "familia"}
    ]


def test_m03_rejects_premium_before_pending_check():
    """Before: el unico candidato premium esta pendiente y el puesto es medio. During: resuelve. After: el motivo es nivel."""
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [{"backend_key": "PREMIUM"}],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": {"messageId": None},
    }
    backends = {"PREMIUM": _backend("PREMIUM", "f", "premium")}
    with pytest.raises(module.SinCandidatoError) as error:
        module.resolve(assignments, "co", backends)
    assert error.value.saltados == [
        {"candidato": {"backend_key": "PREMIUM"}, "motivo": "nivel"}
    ]


def test_mutation_ignoring_excluir_familia_returns_first_candidate(tmp_path):
    """Before: el modulo real excluye f1. During: muta una copia aislada. After: solo el mutante devuelve c1."""
    source = MODULE_PATH.read_text(encoding="utf-8")
    needle = 'if info["familia"].casefold() in excluded:'
    assert source.count(needle) == 1
    mutant_path = tmp_path / "resolver_asignacion_mutant.py"
    mutant_path.write_text(source.replace(needle, "if False:"), encoding="utf-8")
    mutant = _load_module_from(mutant_path, "resolver_asignacion_mutant_family")
    real, assignments, backends = _three_candidate_fixture()
    assert (
        real.resolve(assignments, "co", backends, excluir_familias=("f1",))[
            "candidato"
        ]["backend_key"]
        == "C2"
    )
    assert (
        mutant.resolve(assignments, "co", backends, excluir_familias=("f1",))[
            "candidato"
        ]["backend_key"]
        == "C1"
    )


def test_m04_skips_pending_candidate_and_reports_all_pending():
    """Before: el primer candidato hereda orden nula y el segundo tiene UUID. During: resuelve. After: registra pendiente y falla si todos lo son."""
    module = _load_module()
    assignments = _declaration()
    assignments["co"] = {
        "candidatos": [
            {"backend_key": "C1"},
            {"backend_key": "C2", "orden": _valid_uuid()},
        ],
        "nivel": "medio",
        "refugio": [{"backend_key": "BA05", "cuenta": "codex"}],
        "orden": {"messageId": None},
    }
    backends = {
        "C1": _backend("C1", "f1", "medio"),
        "C2": _backend("C2", "f2", "medio"),
    }
    result = module.resolve(assignments, "co", backends)
    assert result["candidato"]["backend_key"] == "C2"
    assert result["saltados"] == [
        {"candidato": {"backend_key": "C1"}, "motivo": "pendiente_confirmacion"}
    ]
    assignments["co"]["candidatos"] = [{"backend_key": "C1"}]
    with pytest.raises(module.SinCandidatoError) as error:
        module.resolve(assignments, "co", backends)
    assert "pendiente_confirmacion" in str(error.value)
    assert error.value.saltados[0]["motivo"] == "pendiente_confirmacion"


def test_mutation_pending_treated_as_valid_returns_pending_candidate(tmp_path):
    """Before: el modulo real descarta pendientes. During: fuerza is_pendiente a falso en una copia. After: el mutante devuelve c1."""
    module = _load_module()
    source = MODULE_PATH.read_text(encoding="utf-8")
    needle = "def is_pendiente(puesto_data, candidate):"
    start = source.index(needle)
    body_start = source.index("    return", start)
    body_end = source.index("\n\n", body_start)
    mutant_source = source[:body_start] + "    return False" + source[body_end:]
    mutant_path = tmp_path / "resolver_asignacion_mutant.py"
    mutant_path.write_text(mutant_source, encoding="utf-8")
    mutant = _load_module_from(mutant_path, "resolver_asignacion_mutant_pending")
    assignments = _declaration()
    assignments["co"]["candidatos"] = [{"backend_key": "C1"}]
    assignments["co"]["orden"] = {"messageId": None}
    backends = {"C1": _backend("C1", "f1", "medio")}
    with pytest.raises(module.SinCandidatoError):
        module.resolve(assignments, "co", backends)
    assert (
        mutant.resolve(assignments, "co", backends)["candidato"]["backend_key"] == "C1"
    )


def test_m12_real_backends_and_required_assignments():
    """Before: existe la declaracion real. During: inspecciona backends y puestos IM/TR. After: coincide con el registro medido."""
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    expected = [
        "kilo",
        "codex",
        "opencode",
        "claude",
        "antigravity",
        "nan_api",
        "nvidia_api",
        "groq_api",
        "openrouter_api",
        "tokenharbor_api",
        "gemini_api",
        "cohere_api",
        "mistral_api",
        "llm7_api",
        "kiosapi_api",
        "anthropic_api",
        "subq_api",
        "default",
    ]
    assert list(document["backends"]) == expected
    revisor = assignments["im.revisor"]["candidatos"]
    resolved_revisor = module.resolve(
        assignments, "im.revisor", document["ensemble_registry"]["backend_keys"]
    )
    assert resolved_revisor["candidato"] == revisor[0]
    assert resolved_revisor["orden"] == revisor[0]["orden"]["messageId"]
    assert assignments["im.revisor"]["refugio"] == [
        {"backend_key": "BA05", "cuenta": "codex"},
        {"backend_key": "BA269", "cuenta": "brabander"},
    ]
    tr_revisor = module.resolve(
        assignments, "tr.revisor", document["ensemble_registry"]["backend_keys"]
    )
    primero_tr = assignments["tr.revisor"]["candidatos"][0]
    assert tr_revisor["candidato"] == primero_tr
    assert tr_revisor["orden"] == primero_tr["orden"]["messageId"]


def test_panel_lentes_p34_fija_papeles_para_tr_e_im():
    """Before: el panel comparte candidatos pero no papeles explícitos.
    During: resuelve lector y verificador excluyendo las familias de la celda.
    After: ambos papeles son deterministas y todas las familias son distintas.
    """
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    backend_keys = document["ensemble_registry"]["backend_keys"]
    papeles = assignments["lentes_p34"]["papeles"]
    expected_orders = {
        "im": {
            "lector": tuple(papeles["lector"]),
            "verificador": tuple(papeles["verificador"]["im"]),
        },
        "tr": {
            "lector": tuple(papeles["lector"]),
            "verificador": tuple(papeles["verificador"]["tr"]),
        },
    }
    assert {
        cell: module._panel_orders(assignments, cell, backend_keys)
        for cell in ("im", "tr")
    } == expected_orders
    reader_keys = set(expected_orders["im"]["lector"])
    for _cell in ("tr", "im"):
        panel = module.resolve_panel_lentes_p34(
            assignments,
            backend_keys,
            autor_familia="codex",
            revisor_familia="claude",
            celda=_cell,
        )
        selected = [
            panel["revision_1"]["info"],
            panel["revision_2"]["info"],
        ]
        selected_keys = [info["backend_key"] for info in selected]
        assert (
            panel["revision_1"]["info"]["backend_key"]
            == expected_orders[_cell]["lector"][0]
        )
        # No hay declaracion estable para el verificador; un swap interno
        # BA256<->BA257 no se detecta aqui, ver LIMITES del ticket,
        # dueño WOT-2026-088q.
        assert panel["revision_2"]["info"]["backend_key"] not in reader_keys
        assert len(selected_keys) == len(set(selected_keys)) == 2
        assert all(key in backend_keys for key in selected_keys)
        assert all(
            any(
                candidate.get("backend_key") == key
                for candidate in assignments["lentes_p34"]["candidatos"]
            )
            for key in selected_keys
        )
        families = {info["familia"] for info in selected}
        families.update(
            {
                "codex",
                "claude",
            }
        )
        assert len(families) == 4


def test_panel_pair_general_gate_uses_real_alta_and_guard_paths(tmp_path):
    """Las puertas reales comparten el panel aunque no coincida con la plana.

    Before: la lista plana comienza por BA256/BA273.
    During: una copia declara BA259 como lector y BA257 como verificador, y
        recorre ambas celdas y todas las familias con pareja resoluble.
    After: alta admite la pareja del panel en cualquier orden, mientras el
        guard admite sus modelos y rechaza una lente plana fuera del panel.
    """
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    backend_keys = document["ensemble_registry"]["backend_keys"]
    mutated = json.loads(json.dumps(document))
    mutated["asignaciones"]["lentes_p34"]["papeles"]["lector"] = [
        "BA259",
        "BA273",
    ]
    for cell in ("im", "tr"):
        mutated["asignaciones"]["lentes_p34"]["papeles"]["verificador"][cell] = [
            "BA257",
            "BA256",
            "BA271",
            "BA267",
        ]
    agents_path = tmp_path / "agents-panel-mutant.json"
    agents_path.write_text(json.dumps(mutated), encoding="utf-8")
    registry_spec = importlib.util.spec_from_file_location(
        "registry_ops_panel_gate", MODULE_PATH.with_name("registry_ops.py")
    )
    registry = importlib.util.module_from_spec(registry_spec)
    registry_spec.loader.exec_module(registry)
    guard_path = MODULE_PATH.parents[2] / ".agent" / "hooks" / "guard_model_level.py"
    guard_spec = importlib.util.spec_from_file_location(
        "guard_model_level_panel_gate", guard_path
    )
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    families = sorted(
        {
            info.get("family")
            for info in backend_keys.values()
            if isinstance(info, dict) and isinstance(info.get("family"), str)
        }
    )
    checked = 0
    for cell in ("im", "tr"):
        reviewer_post = f"{cell}.revisor"
        author_post = "im.builder" if cell == "im" else "tr.escritor"
        role = "implantacion" if cell == "im" else "triaje"
        for author in families:
            try:
                reviewer = module.resolve(
                    assignments,
                    reviewer_post,
                    backend_keys,
                    excluir_familias=(author,),
                )["info"]["familia"]
                panel = module.resolve_panel_lentes_p34(
                    mutated["asignaciones"],
                    backend_keys,
                    author,
                    reviewer,
                    celda=cell,
                )
            except (module.AsignacionError, module.SinCandidatoError, KeyError):
                continue
            labels = [
                panel[name]["info"]["backend"] + "|" + panel[name]["info"]["model"]
                for name in ("revision_1", "revision_2")
            ]
            item = {
                "celda_asignacion": {
                    "resolucion": {
                        "puestos": {
                            author_post: {"familia": author},
                            reviewer_post: {"familia": reviewer},
                        }
                    }
                }
            }
            assert registry._validate_lentes_previstas(
                role,
                "2026-12-22T10:00:00+01:00",
                json.dumps(list(reversed(labels))),
                item=item,
                agents_json=agents_path,
            ) == list(reversed(labels))
            flight = tmp_path / f"flight-{cell}-{author}"
            flight.mkdir(exist_ok=True)
            for panel_item in panel.values():
                result = guard._cell_gate(
                    MODULE_PATH.parents[2],
                    flight,
                    ("lentes_p34", author, cell),
                    ("lentes_p34", author, cell),
                    {"model": panel_item["info"]["model"]},
                    panel_item["info"]["model"],
                    backend_keys,
                    mutated["asignaciones"],
                )
                assert result is None
            flat = registry._eligible_lens_specs(agents_path, author)
            accepted_models = {
                panel_item["info"]["model"] for panel_item in panel.values()
            }
            rejected = next(
                (spec for spec in flat[:2] if spec["model"] not in accepted_models),
                None,
            )
            if rejected is not None:
                assert (
                    guard._cell_gate(
                        MODULE_PATH.parents[2],
                        flight,
                        ("lentes_p34", author, cell),
                        ("lentes_p34", author, cell),
                        {"model": rejected["model"]},
                        rejected["model"],
                        backend_keys,
                        mutated["asignaciones"],
                    )
                    == 2
                )
            checked += 1
    assert checked >= 2


@pytest.mark.parametrize("mutation", ["missing", "malformed"])
def test_panel_declaration_never_falls_back_to_flat_candidates(mutation):
    """Un panel ausente o corrupto se rechaza sin usar ``candidatos[:2]``."""
    module = _load_module()
    _document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    assignments = json.loads(json.dumps(assignments))
    if mutation == "missing":
        assignments["lentes_p34"].pop("papeles")
    else:
        assignments["lentes_p34"]["papeles"]["verificador"]["tr"] = "BA256"
    with pytest.raises(module.AsignacionError, match="papeles"):
        module.resolve_panel_lentes_p34(
            assignments,
            _document["ensemble_registry"]["backend_keys"],
            "codex",
            "claude",
            celda="tr",
        )


def test_panel_lentes_p34_reserva_lector_es_la_primera_declarada():
    """Before: el primer lector queda excluido por la familia del autor.
    During: resuelve el papel lector con las reservas declaradas en el panel.
    After: revision_1 es la primera reserva, nunca un candidato distinto.
    """
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    reserves = assignments["lentes_p34"]["papeles"]["lector"][1:]
    result = module.resolve_panel_lentes_p34(
        assignments,
        document["ensemble_registry"]["backend_keys"],
        autor_familia="qwen",
        revisor_familia="claude",
        celda="im",
    )
    assert result["revision_1"]["info"]["backend_key"] == reserves[0]


def test_panel_lentes_p34_no_recurre_a_ba259_si_falla_verificador():
    """Before: los candidatos de verificacion pueden quedar fuera por nivel.
    During: fuerza ese estado en una copia de registro, dejando BA259 elegible.
    After: el papel verificador falla explícitamente y no devuelve BA259.
    """
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    backend_keys = json.loads(json.dumps(document["ensemble_registry"]["backend_keys"]))
    verifier_keys = [
        candidate.get("backend_key")
        for candidate in assignments["lentes_p34"]["candidatos"]
        if candidate.get("backend_key")
        and backend_keys[candidate["backend_key"]].get("family")
        not in {"qwen", "gemma"}
    ]
    assert verifier_keys
    for key in verifier_keys:
        backend_keys[key]["niveles"] = ["premium"]
    with pytest.raises(module.SinCandidatoError):
        module.resolve_panel_lentes_p34(
            assignments,
            backend_keys,
            autor_familia="codex",
            revisor_familia="claude",
            celda="im",
        )


def test_panel_lentes_p34_reserva_lector_requiere_orden():
    """Before: el lector tiene reservas declaradas, todas con orden.
    During: les quita la orden efectiva en una copia de asignaciones.
    After: ninguna reserva se considera elegible y la resolución falla.
    """
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    assignments = json.loads(json.dumps(assignments))
    reserves = set(assignments["lentes_p34"]["papeles"]["lector"][1:])
    for item in assignments["lentes_p34"]["candidatos"]:
        if item.get("backend_key") in reserves:
            item.pop("orden", None)
    with pytest.raises(module.SinCandidatoError):
        module.resolve_panel_lentes_p34(
            assignments,
            document["ensemble_registry"]["backend_keys"],
            autor_familia="qwen",
            revisor_familia="claude",
            celda="im",
        )


def test_ba273_verificador_tr_inalcanzable_en_una_sola_llamada_por_p33():
    """D-1 (WOT-2026-567), limite medido: aunque BA273 este en
    orden de verificador TR, P33 (independencia de familia) excluye su familia qwen
    de la revision 2 en cuanto la revision 1 ya la uso, y BA273 es igual de
    inelegible para ambos papeles cuando no lo esta en el MISMO snapshot de
    backend_keys. Forzar la caida de BA273+BA257+BA271 sigue resolviendo
    BA267, nunca BA273, en el papel verificador. Esta prueba fija el limite
    para que no se reporte como regresion futura.
    """
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    backend_keys = json.loads(json.dumps(document["ensemble_registry"]["backend_keys"]))
    for key in ("BA273", "BA256", "BA257", "BA271"):
        backend_keys[key]["niveles"] = ["premium"]
    panel = module.resolve_panel_lentes_p34(
        assignments, backend_keys, "codex", "claude", celda="tr"
    )
    assert panel["revision_1"]["info"]["backend_key"] == "BA259"
    assert panel["revision_2"]["info"]["backend_key"] == "BA267"


def test_mutation_extra_backend_key_changes_backends_list(tmp_path):
    """Before: hay una lista base de backends. During: anade una clave solo en una copia. After: la lista deja de coincidir."""
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    expected = list(document["backends"])
    mutated = json.loads(json.dumps(document))
    mutated["backends"]["extra_backend"] = {}
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(mutated), encoding="utf-8")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert list(loaded["backends"]) != expected


def test_real_derived_eligible_and_pending_posts():
    """Before: existe la declaracion real. During: deriva cobertura y resuelve pendientes. After: respeta orden y filtros."""
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    eligible = module.derive_eligible(assignments, document)
    declared = document["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_motor"
    ]["backend_keys"]
    registry = document["ensemble_registry"]["backend_keys"]
    assert eligible == declared
    assert len(eligible) == len(set(eligible))
    assert all(key in registry for key in eligible)
    excluded = set(
        document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
            "excluded_backend_keys"
        ]
    )
    assert not excluded.intersection(eligible)
    backends = document["ensemble_registry"]["backend_keys"]
    tr_subagentes = module.resolve(assignments, "tr.subagentes", backends)
    assert tr_subagentes["candidato"]["backend_key"] == "BA273"
    resolved = module.resolve(assignments, "im.subagentes", backends)
    assert (
        resolved["candidato"]["instanceId"],
        resolved["candidato"]["cuenta"],
    ) == ("claudeAgent_alvarovans", "alvarovans")
    # El panel declara el orden de co_subagentes; el modelo concreto es dato del panel.
    co_subagentes = assignments["co_subagentes"]["candidatos"]
    resolved = module.resolve(assignments, "co_subagentes", backends)
    assert resolved["candidato"] == co_subagentes[0]
    assert resolved["orden"] == co_subagentes[0]["orden"]["messageId"]
    # Orden de usuario 2026-12-22: cambiar el modelo de un puesto es una linea del
    # panel. Se comprueba que manda el primer candidato declarado, no cual es.
    for puesto in ("co", "supervisora"):
        primero = assignments[puesto]["candidatos"][0]
        resuelto = module.resolve(assignments, puesto, backends)
        assert resuelto["candidato"] == primero
        assert resuelto["orden"] == primero["orden"]["messageId"]
    triador = module.resolve(assignments, "tr.triador", backends)
    primero_triador = assignments["tr.triador"]["candidatos"][0]
    assert triador["candidato"] == primero_triador
    assert triador["orden"] == primero_triador["orden"]["messageId"]
    im_revisor = module.resolve(assignments, "im.revisor", backends)
    primero_revisor = assignments["im.revisor"]["candidatos"][0]
    assert im_revisor["candidato"] == primero_revisor
    assert im_revisor["orden"] == primero_revisor["orden"]["messageId"]
    reserva = module.resolve(
        assignments, "im.revisor", backends, excluir_familias=("mimo",)
    )
    data_revisor = assignments["im.revisor"]
    primero_sin_mimo = next(
        candidate
        for candidate in data_revisor["candidatos"]
        if module.candidate_info(candidate, backends)["familia"] != "mimo"
    )
    assert reserva["candidato"] == primero_sin_mimo
    assert (
        reserva["orden"]
        == primero_sin_mimo.get("orden", data_revisor["orden"])["messageId"]
    )
    # Orden 295188af (2026-12-08): codex tiene dos cuentas en tr.revisor (codex
    # y gamsgo); si una se agota, resuelve la otra. Si cae la familia que va
    # delante (gemini, orden 9eb75394 de 2026-12-25), entra codex.
    preferred = module.resolve(
        assignments, "tr.revisor", backends, excluir_familias=("gemini",)
    )
    exhausted = module.resolve(
        assignments,
        "tr.revisor",
        backends,
        excluir_familias=("gemini",),
        cuentas_agotadas=("codex",),
    )
    assert preferred["candidato"]["cuenta"] == "codex"
    assert exhausted["candidato"]["cuenta"] == "gamsgo"
    assert exhausted["candidato"]["backend_key"] == "BA05"
    # Orden c777967d (2026-11-27): bucle_retro confirmado, con reservas
    # qwen4 > qwen3.6 > gemma4 > deepseek-free detras de la primera opcion.
    orden_reservas = "c777967d-7de0-4c0b-ab6a-4790fb8d6285"
    for post, primera, familia in (("bucle_retro", "BA05", "codex"),):
        resolved = module.resolve(assignments, post, backends)
        assert (resolved["candidato"]["backend_key"], resolved["orden"]) == (
            primera,
            orden_reservas,
        )
        reserva = module.resolve(
            assignments, post, backends, excluir_familias=(familia,)
        )
        assert reserva["candidato"]["backend_key"] == "BA273"
        ultima = module.resolve(
            assignments, post, backends, excluir_familias=(familia, "qwen", "gemma")
        )
        assert ultima["candidato"]["backend_key"] == "BA261"
    first = module.resolve(
        assignments, "lentes_p34", backends, excluir_familias=("codex", "claude")
    )
    second = module.resolve(
        assignments,
        "lentes_p34",
        backends,
        excluir_familias=("codex", "claude", "qwen"),
    )
    assert first["candidato"] in assignments["lentes_p34"]["candidatos"]
    assert first["info"]["familia"] not in {"codex", "claude"}
    assert second["info"]["tipo"] == "backend_key"
    assert second["candidato"] in assignments["lentes_p34"]["candidatos"]
    assert second["info"]["familia"] not in {"codex", "claude", "qwen"}


def test_cli_main_success_pending_and_unreadable(tmp_path, capsys):
    """Before: hay declaracion real, puesto pendiente y ruta inexistente. During: ejecuta main en tres modos. After: devuelve 0, 2 y 3."""
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    assert module.main(["im.revisor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["puesto"] == "im.revisor"
    assert module.main(["co_subagentes"]) == 0
    output = capsys.readouterr()
    co_subagentes = assignments["co_subagentes"]
    primero = co_subagentes["candidatos"][0]
    backends = document["ensemble_registry"]["backend_keys"]
    familia = module.candidate_info(primero, backends)["familia"]
    orden = primero.get("orden", co_subagentes["orden"])["messageId"]
    expected_level = _declared_level(module, primero, backends)
    assert output.out.strip() == f"co_subagentes: {familia} {expected_level} ({orden})"
    assert not output.err
    pendiente = json.loads(json.dumps(document))
    puesto = pendiente["asignaciones"]["co_subagentes"]
    puesto["orden"] = {"messageId": None}
    for candidate in puesto["candidatos"]:
        candidate.pop("orden", None)
    pendiente_path = tmp_path / "pendiente.json"
    pendiente_path.write_text(json.dumps(pendiente), encoding="utf-8")
    assert module.main(["co_subagentes", "--agents-json", str(pendiente_path)]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "pendiente_confirmacion" in output.err
    assert (
        module.main(
            [
                "lentes_p34",
                "--excluir-familia",
                "codex",
                "--excluir-familia",
                "claude",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["candidato"]["backend_key"] in {
        candidate["backend_key"]
        for candidate in assignments["lentes_p34"]["candidatos"]
        if "backend_key" in candidate
    }
    assert (
        module.main(["im.revisor", "--agents-json", str(tmp_path / "missing.json")])
        == 3
    )
    assert capsys.readouterr().err


def test_hash_is_stable_scoped_and_changes_with_assignment():
    """Before: hay declaracion real. During: modifica copias dentro y fuera del subarbol. After: solo el cambio interno altera hash."""
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    first = module.short_hash(assignments)
    assert first == module.short_hash(assignments)
    changed = json.loads(json.dumps(assignments))
    co_matches = [changed["co"]["candidatos"][0]]
    co_matches[0]["backend_key"] = "BA269"
    assert module.short_hash(changed) != first
    document_copy = json.loads(json.dumps(document))
    document_copy["role_models"]["BUILDER"] = "changed-outside-subtree"
    assert module.short_hash(document["asignaciones"]) == module.short_hash(
        document_copy["asignaciones"]
    )


@pytest.mark.parametrize("motivo", ["", "   "], ids=["vacio", "espacios"])
@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_hashed_alta_rejects_blank_motivo(tmp_path, motivo, apply):
    """Before: el motivo puede ser vacio textual. During: intenta alta hashed. After: RegistryError rc 2 en dry-run y apply."""
    registry_ops = _load_registry_ops()
    agents, registry, roster = _round3_fixture(tmp_path)
    args = _alta_args(registry_ops, agents, registry, "im", apply=apply, motivo=motivo)
    if apply:
        args.extend(["--roster", str(roster)])
    assert registry_ops.main(args) == 2


def test_hashed_alta_accepts_nonblank_motivo(tmp_path):
    """Before: un motivo textual no vacio identifica la alta. During: ejecuta dry-run. After: rc 0."""
    registry_ops = _load_registry_ops()
    agents, registry, _roster = _round3_fixture(tmp_path)
    args = _alta_args(registry_ops, agents, registry, "im", motivo="motivo valido")
    assert registry_ops.main(args) == 0


def test_mutation_blank_motivo_accepted_without_strip(tmp_path, capsys):
    """Before: el control real rechaza espacios. During: muta una copia para omitir strip. After: el mutante crea recibo que el checker rechaza."""
    source = (MODULE_PATH.parents[0] / "registry_ops.py").read_text(encoding="utf-8")
    needle = "if not isinstance(motivo, str) or not motivo.strip():"
    assert source.count(needle) == 1
    mutant_path = tmp_path / "registry_ops_motivo_mutant.py"
    mutant_path.write_text(
        source.replace(needle, "if not isinstance(motivo, str) or not motivo:"),
        encoding="utf-8",
    )
    (tmp_path / "check_cell_conformance.py").write_text(
        (MODULE_PATH.parents[0] / "check_cell_conformance.py").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    (tmp_path / "resolver_asignacion.py").write_text(
        MODULE_PATH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    mutant = _load_module_from(mutant_path, "registry_ops_motivo_mutant")
    agents, registry, _roster = _round3_fixture(tmp_path / "fixture")
    args = _alta_args(mutant, agents, registry, "im", motivo="   ")
    assert mutant.main(args) == 0
    item = json.loads(capsys.readouterr().out)
    checker = _load_module_from(
        tmp_path / "check_cell_conformance.py", "checker_motivo_mutant"
    )
    assert checker.check_im([item], "2026-11-24", agents_json=agents) == 2


def _assert_current_eligible_note(document):
    """Valida el contrato vigente de la nota de cobertura derivada."""
    note = document["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_motor"
    ]["note"]
    assert isinstance(note, str)
    assert "asignaciones.lentes_p34" in note
    assert "render_asignaciones.py --apply" in note
    assert all(key not in note for key in ("BA03", "BA254", "BA02", "BA06"))


def test_real_eligible_note_describes_derived_view():
    """Before: la nota acompana la vista derivada. During: lee agents.json real. After: conserva instrucciones y no enumera claves antiguas."""
    document = json.loads(
        (MODULE_PATH.parents[2] / ".agent" / "config" / "agents.json").read_text(
            encoding="utf-8"
        )
    )
    _assert_current_eligible_note(document)


def test_mutation_stale_eligible_note_cited_old_keys(tmp_path):
    """Before: una copia sana cumple la nota. During: sustituye la nota por la antigua. After: las mismas aserciones detectan la mutacion."""
    source = MODULE_PATH.parents[2] / ".agent" / "config" / "agents.json"
    document = json.loads(source.read_text(encoding="utf-8"))
    mutated = json.loads(json.dumps(document))
    mutated["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
        "note"
    ] = "BA03 y BA254 y BA02 y BA06 eran elegibles."
    with pytest.raises(AssertionError):
        _assert_current_eligible_note(mutated)


def _384b_backend(key, family="familia_a", level="medio"):
    """Before: clave sintetica y metadatos minimos. During: crea un registro activo. After: devuelve backend_keys valido."""
    return {
        "backend": "backend_a",
        "model": f"modelo-{key}",
        "family": family,
        "nivel": level,
        "niveles": [level],
        "esfuerzo": "medio",
        "status": "active",
    }


def _384b_panel(with_bad=None, registered_bad=False):
    """Before: panel P34 aislado. During: anade una clave defectuosa. After: devuelve asignaciones y registro sinteticos."""
    keys = ["K1", "K2", "K3", "K4"]
    backend_keys = {key: _384b_backend(key, f"familia_{key}") for key in keys}
    order = {"messageId": "f130d0e9-6480-4a2c-adb0-b68fd31b9fc0"}
    candidates = [{"backend_key": key, "orden": order} for key in keys]
    papeles = {
        "lector": ["K1", "K2"],
        "verificador": {"im": ["K3"], "tr": ["K4"]},
        "riesgo": ["K1", "K2"],
    }
    if with_bad:
        if with_bad == "verificador_im":
            lista = papeles["verificador"]["im"]
        elif with_bad == "verificador_tr":
            lista = papeles["verificador"]["tr"]
        else:
            lista = papeles[with_bad]
        lista.append("K_MALA")
        if registered_bad:
            candidates.append({"backend_key": "K_MALA", "orden": order})
    assignments = {
        "lentes_p34": {
            "candidatos": candidates,
            "nivel": "medio",
            "refugio": [],
            "orden": order,
            "papeles": papeles,
        }
    }
    return assignments, backend_keys


def _384b_error(call):
    """Before: call puede fallar. During: captura la clase y mensaje. After: devuelve texto estable para aserciones."""
    try:
        return f"sin error: {call()}"
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def test_384b_b01b_leer_a_secas_ve_el_alias_distinto(tmp_path):
    """Before: copia real con alias divergente. During: carga sin sincronizar. After: informa alias divergente."""
    module = _load_module()
    document = json.loads(module.DEFAULT_AGENTS_JSON.read_text(encoding="utf-8"))
    document["asignaciones"]["tr.escritor"]["candidatos"] = list(
        reversed(document["asignaciones"]["tr.escritor"]["candidatos"])
    )
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    text = _384b_error(lambda: module.load_declaration(path))
    assert "alias divergente" in text, f"b-01b alias: {text}"


@pytest.mark.parametrize(
    "defecto", ["sin_candidato", "sin_registro"], ids=["sin_candidato", "sin_registro"]
)
@pytest.mark.parametrize(
    "lista",
    ["lector", "verificador_im", "verificador_tr", "riesgo"],
    ids=["lector", "verificador_im", "verificador_tr", "riesgo"],
)
@pytest.mark.parametrize(
    "entrada", ["next_reserve", "panel"], ids=["next_reserve", "panel"]
)
def test_384b_b02_clave_mala_se_rechaza(entrada, lista, defecto):
    """Before: una lista contiene K_MALA. During: se solicita una cadena o panel. After: AsignacionError nombra lista y origen."""
    module = _load_module()
    assignments, backend_keys = _384b_panel(lista, defecto == "sin_registro")
    celda = "tr" if lista == "verificador_im" else "im"
    cadena = f"{celda}.lector"
    if entrada == "next_reserve":

        def call():
            return module.next_reserve(assignments, backend_keys, cadena)
    else:

        def call():
            return module.resolve_panel_lentes_p34(
                assignments, backend_keys, "autor", "revisor", celda=celda
            )

    text = _384b_error(call)
    expected = "asignaciones.lentes_p34.papeles." + lista.replace(
        "verificador_", "verificador."
    )
    origin = (
        "ensemble_registry.backend_keys"
        if defecto == "sin_registro"
        else "asignaciones.lentes_p34.candidatos"
    )
    assert text.startswith("AsignacionError:"), f"b-02 clase: {text}"
    assert "K_MALA" in text, f"b-02 clave: {text}"
    assert expected in text, f"b-02 lista: {text}"
    assert origin in text, f"b-02 origen: {text}"


def test_384b_b02_la_cadena_de_riesgo_tambien_valida():
    """Validate the risk reserve chain before selecting a candidate.

    Before: the synthetic risk paper list ends with an undeclared key.
    During: call ``next_reserve`` for the risk chain through the production API.
    After: ``AsignacionError`` names the bad key and the risk paper path.
    """
    module = _load_module()
    assignments, backend_keys = _384b_panel("riesgo")
    text = _384b_error(lambda: module.next_reserve(assignments, backend_keys, "riesgo"))
    assert text.startswith("AsignacionError:"), f"b-02 clase: {text}"
    assert "K_MALA" in text, f"b-02 clave: {text}"
    assert "asignaciones.lentes_p34.papeles.riesgo" in text, f"b-02 lista: {text}"


@pytest.mark.parametrize(
    "filtro", ["familia", "nivel", "cuenta"], ids=["familia", "nivel", "cuenta"]
)
def test_384b_b02b_no_elegible_se_salta(filtro):
    """Before: el primer candidato no es elegible. During: resuelve la reserva. After: el segundo candidato gana."""
    module = _load_module()
    assignments, backend_keys = _384b_panel()
    if filtro == "familia":
        backend_keys["K1"]["family"] = "prohibida"
        text = _384b_error(
            lambda: module.next_reserve(
                assignments,
                backend_keys,
                "im.lector",
                excluir_familias=["prohibida"],
            )["candidato"]["backend_key"]
        )
    elif filtro == "nivel":
        backend_keys["K1"]["nivel"] = "premium"
        backend_keys["K1"]["niveles"] = ["premium"]
        text = _384b_error(
            lambda: module.resolve_panel_lentes_p34(
                assignments, backend_keys, "familia_a", "familia_b", celda="im"
            )["revision_1"]["info"]["backend_key"]
        )
    else:
        assignments["lentes_p34"]["candidatos"][0]["cuenta"] = "agotada"
        text = _384b_error(
            lambda: module.resolve(
                assignments, "lentes_p34", backend_keys, cuentas_agotadas=["agotada"]
            )["candidato"]["backend_key"]
        )
    assert text == "sin error: K2", f"b-02b candidato: {text}"


def test_384b_b02b_el_panel_vivo_resuelve_las_cinco_cadenas():
    """Before: panel vivo y registro activo. During: consulta sus cadenas. After: cada cadena devuelve una clave de su lista."""
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    backends = document["ensemble_registry"]["backend_keys"]
    for chain in (*module.PANEL_RESERVE_CHAINS, "riesgo"):
        allowed = assignments["lentes_p34"]["papeles"]
        if chain == "riesgo":
            expected = allowed["riesgo"]
        else:
            celda, papel = chain.split(".")
            expected = allowed[papel] if papel == "lector" else allowed[papel][celda]
        text = _384b_error(
            lambda chain=chain: module.next_reserve(assignments, backends, chain)[
                "candidato"
            ]["backend_key"]
        )
        assert text.startswith("sin error: "), f"b-02b cadena: {chain} {text}"
        assert text.removeprefix("sin error: ") in expected, (
            f"b-02b cadena: {chain} {text}"
        )


def test_384b_b03_la_lista_manda_en_el_riesgo():
    """Before: dos listas de riesgo sinteticas. During: invierte su orden. After: cambia la primera reserva."""
    module = _load_module()
    assignments, backends = _384b_panel()
    first = _384b_error(
        lambda: module.next_reserve(assignments, backends, "riesgo")["candidato"][
            "backend_key"
        ]
    )
    assignments["lentes_p34"]["papeles"]["riesgo"].reverse()
    second = _384b_error(
        lambda: module.next_reserve(assignments, backends, "riesgo")["candidato"][
            "backend_key"
        ]
    )
    assert first == "sin error: K1", f"b-03 primera: {first}"
    assert second == "sin error: K2", f"b-03 invertida: {second}"


def test_384b_b03_sin_lista_de_riesgo_error_que_la_nombra():
    """Before: falta riesgo. During: consulta la reserva. After: el error nombra el campo."""
    module = _load_module()
    assignments, backends = _384b_panel()
    del assignments["lentes_p34"]["papeles"]["riesgo"]
    text = _384b_error(
        lambda: module.next_reserve(assignments, backends, "riesgo")["candidato"][
            "backend_key"
        ]
    )
    assert "asignaciones.lentes_p34.papeles.riesgo" in text, f"b-03 riesgo: {text}"


def test_384b_b03_la_constante_no_existe():
    """Before: modulo cargado. During: comprueba la API. After: no queda la constante antigua."""
    module = _load_module()
    assert not hasattr(module, "RISK_RESERVE_CHAIN"), "b-03 constante antigua presente"


def test_229y_y01_panel_sin_los_dos_puestos():
    """Before: el panel real ya fue actualizado por el molde.
    During: carga la declaracion y busca los dos puestos retirados en sus listas.
    After: ningun puesto retirado aparece en el panel o en las celdas IM.
    """
    module = _load_module()
    document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    for puesto in ("im.v1", "lente_de_cierre"):
        assert puesto not in module.PUESTOS, (
            f"y-01: puesto presente en PUESTOS: {puesto}"
        )
        assert puesto not in assignments, (
            f"y-01: puesto presente en asignaciones: {puesto}"
        )
        assert puesto not in document["asignaciones"], (
            f"y-01: puesto presente en documento: {puesto}"
        )
    assert "v1" not in document["celdas"]["im"], (
        f"y-01: v1 presente en celdas.im: {document['celdas']['im']}"
    )


def test_229y_y01_copias_al_dia():
    """Before: las copias del panel se generan desde agents.json.
    During: ejecuta el comprobador de copias desde la raiz del repositorio.
    After: las copias materializadas estan sincronizadas.
    """
    result = subprocess.run(
        [
            sys.executable,
            "scripts/flight/render_asignaciones.py",
            "--check",
        ],
        cwd=MODULE_PATH.parents[2],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"y-01: rc={result.returncode} salida={result.stdout}{result.stderr}"
    )


@pytest.mark.parametrize(
    "puesto",
    ["im.v1", "lente_de_cierre"],
    ids=["im.v1", "lente_de_cierre"],
)
def test_229y_y01_devolver_uno_falla(tmp_path, puesto):
    """Before: el panel real no declara el puesto retirado.
    During: anade una copia profunda de bucle_retro en un agents.json temporal.
    After: load_declaration rechaza el puesto restaurado con AsignacionError.
    """
    module = _load_module()
    document, _ = module.load_declaration(module.DEFAULT_AGENTS_JSON)
    mutated = copy.deepcopy(document)
    mutated["asignaciones"][puesto] = copy.deepcopy(
        mutated["asignaciones"]["bucle_retro"]
    )
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(mutated), encoding="utf-8")
    try:
        module.load_declaration(path)
    except module.AsignacionError as error:
        assert (
            str(error)
            == "asignaciones debe contener exactamente los puestos declarados"
        ), f"y-01: error de panel={error}"
    else:
        raise AssertionError(
            f"y-01: load_declaration acepto puesto restaurado: {puesto}"
        )


@pytest.mark.parametrize(
    "puesto",
    ["im.v1", "lente_de_cierre"],
    ids=["im.v1", "lente_de_cierre"],
)
@pytest.mark.parametrize(
    "via", ["resolve", "recibo", "orden"], ids=["resolve", "recibo", "orden"]
)
def test_229y_y02_retirado_dice_que_usar(tmp_path, capsys, via, puesto):
    """Before: el usuario intenta usar un puesto retirado por tres vias.
    During: ejecuta resolvedor, recibo u orden CLI sobre el panel real.
    After: cada via devuelve la frase exacta que indica el puesto sustituto.
    """
    expected = {
        "im.v1": "im.v1 esta retirado: el diff previo al commit lo revisa im.revisor, y una lente se lanza con puesto=lentes_p34",
        "lente_de_cierre": "lente_de_cierre esta retirado: una lente se lanza con puesto=lentes_p34",
    }[puesto]
    module = _load_module()
    if via == "resolve":
        document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
        try:
            module.resolve(
                assignments, puesto, document["ensemble_registry"]["backend_keys"]
            )
        except module.AsignacionError as error:
            assert str(error) == expected, f"y-02: mensaje resolve={error}"
        else:
            raise AssertionError(f"y-02: resolve acepto puesto={puesto}")
    elif via == "recibo":
        evidence = tmp_path / "evidencia.txt"
        constancia = tmp_path / "constancia.jsonl"
        evidence.write_text("evidencia", encoding="utf-8")
        code = module.main(
            [
                "recibo",
                "--puesto",
                puesto,
                "--candidato",
                "BA273",
                "--motivo",
                "caida",
                "--rc",
                "1",
                "--evidencia",
                str(evidence),
                "--constancia",
                str(constancia),
            ]
        )
        captured = capsys.readouterr()
        assert code == 2, f"y-02: rc recibo={code} stderr={captured.err}"
        assert expected in captured.err, f"y-02: mensaje recibo={captured.err}"
        assert not constancia.exists(), f"y-02: constancia creada={constancia}"
    else:
        try:
            module.main([puesto])
        except SystemExit as error:
            captured = capsys.readouterr()
            assert error.code == 2, f"y-02: rc orden={error.code}"
            assert expected in captured.err, f"y-02: mensaje orden={captured.err}"
        else:
            raise AssertionError(f"y-02: orden acepto puesto={puesto}")


@pytest.mark.parametrize(
    "via", ["resolve", "recibo", "orden"], ids=["resolve", "recibo", "orden"]
)
def test_229y_y02_inventado_conserva_mensaje(tmp_path, capsys, via):
    """Before: el puesto inventado no pertenece al registro ni a los retirados.
    During: lo pasa por cada via publica del resolvedor.
    After: conserva el diagnostico de desconocido o de eleccion invalida.
    """
    module = _load_module()
    if via == "resolve":
        document, assignments = module.load_declaration(module.DEFAULT_AGENTS_JSON)
        try:
            module.resolve(
                assignments, "inventado", document["ensemble_registry"]["backend_keys"]
            )
        except module.AsignacionError as error:
            assert str(error) == "puesto desconocido: inventado", (
                f"y-02: mensaje resolve={error}"
            )
        else:
            raise AssertionError("y-02: resolve acepto puesto inventado")
    elif via == "recibo":
        evidence = tmp_path / "evidencia.txt"
        constancia = tmp_path / "constancia.jsonl"
        evidence.write_text("evidencia", encoding="utf-8")
        code = module.main(
            [
                "recibo",
                "--puesto",
                "inventado",
                "--candidato",
                "BA273",
                "--motivo",
                "caida",
                "--rc",
                "1",
                "--evidencia",
                str(evidence),
                "--constancia",
                str(constancia),
            ]
        )
        captured = capsys.readouterr()
        assert code == 2, f"y-02: rc recibo={code} stderr={captured.err}"
        assert "puesto desconocido: inventado" in captured.err, (
            f"y-02: mensaje recibo={captured.err}"
        )
    else:
        try:
            module.main(["inventado"])
        except SystemExit as error:
            captured = capsys.readouterr()
            assert error.code == 2, f"y-02: rc orden={error.code}"
            assert "invalid choice: 'inventado'" in captured.err, (
                f"y-02: mensaje orden={captured.err}"
            )
        else:
            raise AssertionError("y-02: orden acepto puesto inventado")


def test_229y_y04_copias_iguales():
    """Before: resolvedor y gancho declaran la politica de retirados.
    During: carga ambos modulos por ruta y compara sus mapas.
    After: las copias tienen las mismas dos claves y frases.
    """
    module = _load_module()
    hook_path = MODULE_PATH.parents[2] / ".agent" / "hooks" / "guard_model_level.py"
    spec = importlib.util.spec_from_file_location("guard_model_level_229y", hook_path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    assert hook.RETIRED_POSTS == module.PUESTOS_RETIRADOS, (
        f"y-04: copias distintas: {hook.RETIRED_POSTS} != {module.PUESTOS_RETIRADOS}"
    )
    assert set(module.PUESTOS_RETIRADOS) == {"im.v1", "lente_de_cierre"}, (
        f"y-04: claves inesperadas: {module.PUESTOS_RETIRADOS}"
    )


@pytest.mark.parametrize(
    "puesto",
    ["im.v1", "lente_de_cierre"],
    ids=["im.v1", "lente_de_cierre"],
)
def test_229y_y04_fuera_de_las_listas(puesto):
    """Before: los puestos retirados solo viven en los mapas de diagnostico.
    During: inspecciona las listas de puestos y de revisores del gancho.
    After: ningun retirado queda habilitado en una lista ejecutable.
    """
    module = _load_module()
    hook_path = MODULE_PATH.parents[2] / ".agent" / "hooks" / "guard_model_level.py"
    spec = importlib.util.spec_from_file_location(
        "guard_model_level_229y_lists", hook_path
    )
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    assert puesto not in module.PUESTOS, f"y-04: puesto en PUESTOS: {puesto}"
    assert puesto not in hook.REVIEWER_POSTS_REQUIRING_AUTHOR, (
        f"y-04: puesto en revisores: {puesto}"
    )
    assert puesto not in hook.NON_REVIEWER_POSTS, (
        f"y-04: puesto en no revisores: {puesto}"
    )
