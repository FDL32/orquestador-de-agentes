"""Controles de contrato para la composicion TR/IM de WOT-2026-088q."""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import ensemble_dispatch as ed
from scripts.flight import (
    check_cell_conformance as checker,
    record_t3_lens as rtl,
    registry_ops,
    resolver_asignacion as resolver,
)


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".agent" / "config" / "agents.json"
TR_CUTOFF = "2026-12-05T00:00:00+01:00"
UUID_D2 = "5e1a9d97-fe97-4aae-8bc9-4510de7ba131"
MID_BA261 = "10782394-ab0e-4324-a228-897a54724c9b"
UUID_HYDROGEN = "a33de189-46d8-4ac9-8403-7c2ead5fcb3e"


def _config() -> dict:
    """Carga el objeto real para que cada control ejerza la ruta productiva."""
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _tr_session(cell: dict, started: str = TR_CUTOFF) -> dict:
    """Construye una sesion TR minima con fecha de frontera explicita."""
    return {"role": "triaje", "started": started, "celda": cell}


def _tr_declaration() -> dict:
    """Devuelve una declaracion de modelos inyectable en el checker."""
    return {
        "tr": {
            "triador": re.compile(r"(?<![a-z0-9])deepseek-v4-flash(?![a-z0-9])"),
            "escritor": re.compile(r"(?<![a-z0-9])deepseek-v4-flash(?![a-z0-9])"),
            "revisor": re.compile(r"(?<![a-z0-9])gpt[-. ]5[.]6[-. ]luna(?![a-z0-9])"),
            "cuenta": {"preferente": "alvarovans", "refugio": "brabander"},
        }
    }


def _record_args(project_root: Path, output: Path, nonce: str, candidate: str):
    """Construye los argumentos del registrador sin saltar su contrato CLI."""
    return rtl._parser().parse_args(
        [
            "record",
            "--project-root",
            str(project_root),
            "--ticket",
            "WOT-2026-088q",
            "--commit-sha",
            "a" * 40,
            "--loop-id",
            "UNI-2",
            "--nonce",
            nonce,
            "--candidato",
            candidate,
            "--veredicto",
            "APPROVE",
            "--salida",
            str(output),
            "--thread-id",
            "mcp:launch:088q",
        ]
    )


def _record_candidate(
    tmp_path: Path, config: dict, candidate: str
) -> tuple[int, list[dict]]:
    """Ejecuta record real contra un destino efimero y devuelve sus filas."""
    tmp_path.mkdir()
    nonce = ed.emit_nonce(
        tmp_path,
        commit_sha="a" * 40,
        loop_id="UNI-2",
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
        nonce=f"nonce-{candidate.lower()}",
    )[0]
    output = tmp_path / "lens.txt"
    output.write_text(
        f"Confirmado: la resolucion de nivel aplica segun el registro.\n\n"
        f"{nonce}\n\n"
        "```cite\npath: scripts/filter_lens_output.py\nline: 1\n"
        'quote: """Filtro de RUIDO sobre la SALIDA de una lente del ensemble (WOT-2026-027o).\n'
        "```",
        encoding="utf-8",
    )
    previous = rtl._load_config
    rtl._load_config = lambda: config
    try:
        rc = rtl.record(_record_args(tmp_path, output, nonce, candidate))
    finally:
        rtl._load_config = previous
    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    rows = (
        [
            json.loads(line)
            for line in scorecard.read_text(encoding="utf-8").splitlines()
        ]
        if scorecard.exists()
        else []
    )
    return rc, rows


def test_q01_tr_triador_resuelve_claude_brabander():
    """q-01: TR prioriza la sesion Claude de brabander y el alias resuelve igual."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    keys = document["ensemble_registry"]["backend_keys"]
    result = resolver.resolve(assignments, "tr.triador", keys)
    escritor = resolver.resolve(assignments, "tr.escritor", keys)
    assert result["candidato"] == escritor["candidato"]
    assert result["info"]["familia"] == escritor["info"]["familia"] == "claude"
    assert result["candidato"]["instanceId"] == "claudeAgent"
    assert result["candidato"]["cuenta"] == "brabander"
    assert result["orden"] == escritor["orden"] == MID_BA261


def test_q02_tr_escritor_es_tercer_puesto_y_se_exige_en_la_frontera():
    """q-02: el puesto nuevo es resoluble y una celda de dos puestos falla."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    result = resolver.resolve(
        assignments, "tr.escritor", document["ensemble_registry"]["backend_keys"]
    )
    assert result["info"]["familia"] == "claude"
    assert result["candidato"]["instanceId"] == "claudeAgent"
    assert result["candidato"]["cuenta"] == "brabander"
    assert result["orden"] == MID_BA261
    assert resolver.PUESTOS.index("tr.escritor") > resolver.PUESTOS.index("tr.triador")

    declaration = _tr_declaration()
    complete = {
        "triador": "deepseek-v4-flash",
        "escritor": "deepseek-v4-flash",
        "revisor": "codex gpt-5.6-luna",
    }
    assert checker.check_tr([_tr_session(complete)], "2026-12-05", declaration) == 0
    legacy_two_posts = {"triador": complete["triador"], "revisor": complete["revisor"]}
    assert (
        checker.check_tr(
            [_tr_session(legacy_two_posts, "2026-12-04T23:59:59+01:00")],
            "2026-12-04",
            declaration,
        )
        == 0
    )
    incomplete = dict(complete)
    incomplete.pop("escritor")
    assert checker.check_tr([_tr_session(incomplete)], "2026-12-05", declaration) == 2


def test_q03_tr_revisor_es_codex_con_dos_cuentas():
    """q-03: tras la inversion (orden 295188af, 2026-12-08) el revisor TR es codex BA05 con las dos cuentas (codex y gamsgo) y DeepSeek ya no es su primer candidato."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    result = resolver.resolve(
        assignments, "tr.revisor", document["ensemble_registry"]["backend_keys"]
    )
    assert result["info"]["backend_key"] == "BA05"
    candidates = assignments["tr.revisor"]["candidatos"]
    assert [c.get("backend_key") for c in candidates[:2]] == ["BA05", "BA05"]
    assert {c.get("cuenta") for c in candidates[:2]} == {"codex", "gamsgo"}
    assert all(c.get("backend_key") != "BA256" for c in candidates)


def _ba267_en_alto(backend_keys):
    """Before: BA267 es `medio` en el registro real. During: lo sube a `alto` en
    una copia. After: el mecanismo de excepcion de nivel sigue ejercitado."""
    raised = copy.deepcopy(backend_keys)
    raised["BA267"].update(nivel="alto", niveles=["alto"], nivel_max="alto")
    return raised


def test_q04_excepcion_de_nivel_y_panel_por_celda():
    """q-04: solo la autorizacion propia permite superar el techo medio."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    backend_keys = _ba267_en_alto(document["ensemble_registry"]["backend_keys"])
    no_exception = copy.deepcopy(assignments)
    no_exception["lentes_p34"]["candidatos"] = [
        {"backend_key": "BA267", "orden": {"messageId": UUID_D2}}
    ]
    with pytest.raises(resolver.SinCandidatoError) as error:
        resolver.resolve(no_exception, "lentes_p34", backend_keys)
    assert error.value.saltados[0]["motivo"] == "nivel"

    allowed = copy.deepcopy(no_exception)
    allowed["lentes_p34"]["candidatos"][0]["excepcion_nivel"] = {
        "messageId": UUID_D2,
        "hasta": "alto",
    }
    assert (
        resolver.resolve(allowed, "lentes_p34", backend_keys)["info"]["backend_key"]
        == "BA267"
    )

    tr_panel = resolver.resolve_panel_lentes_p34(
        assignments, backend_keys, "deepseek", "claude", celda="tr"
    )
    im_panel = resolver.resolve_panel_lentes_p34(
        assignments, backend_keys, "codex", "claude", celda="im"
    )
    assert set(tr_panel) == {"revision_1", "revision_2"}
    assert set(im_panel) == {"revision_1", "revision_2"}
    assert tr_panel["revision_2"]["info"]["backend_key"] == "BA257"
    assert im_panel["revision_2"]["info"]["backend_key"] in {"BA256", "BA257"}

    tr_fallback = copy.deepcopy(assignments)
    fallback_keys = copy.deepcopy(backend_keys)
    for key in ("BA257", "BA271"):
        fallback_keys[key]["niveles"] = ["premium"]
    tr_panel = resolver.resolve_panel_lentes_p34(
        tr_fallback, fallback_keys, "deepseek", "claude", celda="tr"
    )
    assert tr_panel["revision_2"]["info"]["backend_key"] == "BA267"


def test_q05_record_acepta_excepcion_y_rechaza_alto_no_autorizado(tmp_path):
    """q-05: record acepta BA267 autorizado y rechaza el alto no autorizado."""
    config = _config()
    registry = config["ensemble_registry"]
    registry["backend_keys"] = _ba267_en_alto(registry["backend_keys"])
    rc, rows = _record_candidate(tmp_path / "accepted", config, "BA267")
    assert rc == 0
    assert rows[0]["backend_key"] == "BA267"
    assert rows[0]["peticion"] == UUID_D2

    rejected = copy.deepcopy(config)
    candidate = next(
        item
        for item in rejected["asignaciones"]["lentes_p34"]["candidatos"]
        if item.get("backend_key") == "BA267"
    )
    candidate.pop("excepcion_nivel")
    rc, rows = _record_candidate(tmp_path / "rejected", rejected, "BA267")
    assert rc == 1
    assert rows == []


def test_q06_ba268_manual_inalterado_y_sin_rama_sigue_rechazado(tmp_path):
    """q-06: BA268 conserva su via manual; orden sola no eleva nivel."""
    config = _config()
    rc, rows = _record_candidate(tmp_path / "ba268", config, "BA268")
    assert rc == 0
    assert rows[0]["peticion"] == "dfb52e0e-a467-438e-a5ce-800a07e358ed"

    rejected = copy.deepcopy(config)
    registry = rejected["ensemble_registry"]
    registry["backend_keys"] = _ba267_en_alto(registry["backend_keys"])
    candidate = next(
        item
        for item in rejected["asignaciones"]["lentes_p34"]["candidatos"]
        if item.get("backend_key") == "BA267"
    )
    candidate.pop("excepcion_nivel")
    candidate.pop("auto_select", None)
    rc, rows = _record_candidate(tmp_path / "no-branch", rejected, "BA267")
    assert rc == 1
    assert rows == []


def test_q07_ba260_no_se_reintroduce_en_asignaciones():
    """q-07: el control de regresion mantiene BA260 fuera de todas las celdas."""
    assignments = _config()["asignaciones"]
    scoped = json.dumps(assignments, ensure_ascii=False)
    assert "BA260" not in scoped
    mutant = copy.deepcopy(assignments)
    mutant["lentes_p34"]["candidatos"].append({"backend_key": "BA260"})
    assert "BA260" in json.dumps(mutant, ensure_ascii=False)


def test_q08_p35_y_vistas_regeneradas():
    """q-08: P35 conserva los literales del contrato y las vistas estan frescas."""
    canon = (ROOT / ".agent" / "rules" / "common" / "vuelo_pilares.md").read_text(
        encoding="utf-8"
    )
    phrase = next(line for line in canon.splitlines() if line.startswith("| P35 |"))
    phrase_text = phrase.split("|")[2].strip()
    assert "ver la tabla de lentes y celdas (panel unico, 229a)" in phrase
    assert "Builder y V1 = codex luna" in phrase
    assert "tr.escritor" in phrase
    assert "|" not in phrase_text
    assert ".agent/" not in phrase_text
    result = subprocess.run(
        [sys.executable, "scripts/flight/check_pilares_views_fresh.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_q09_json_y_validador_de_configuracion():
    """q-09: la config real sigue parseando y pasando el guard canonico."""
    json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    result = subprocess.run(
        [sys.executable, "scripts/validate_agent_config.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_q10_render_derivado_incluye_el_puesto_nuevo():
    """q-10: el bloque materializado menciona escritor y Hydrogen."""
    result = subprocess.run(
        [sys.executable, "scripts/flight/render_asignaciones.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    hook = (ROOT / ".agent" / "hooks" / "session_start_hook.py").read_text(
        encoding="utf-8"
    )
    memory = (ROOT / "scripts" / "memory_context.py").read_text(encoding="utf-8")
    assert hook.count("- tr.escritor") == 1
    assert memory.count("- tr.escritor") == 1
    # El bloque muestra solo los primeros candidatos y cuenta el resto (+k):
    # Hydrogen sigue en la cadena declarada, visible o contado.
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    backend_keys = document["ensemble_registry"]["backend_keys"]
    modelos = [
        resolver.candidate_info(candidate, backend_keys)["model"]
        for candidate in assignments["lentes_p34"]["candidatos"]
    ]
    assert "gemini-4-hydrogen-medium" in modelos
    linea = next(
        line
        for line in hook.splitlines()
        if line.lstrip("# ").startswith("- lentes_p34[")
    )
    visibles = linea.split(">")
    ocultos = int(visibles[-1].removeprefix("+")) if visibles[-1][0] == "+" else 0
    assert (len(visibles) - 1 if ocultos else len(visibles)) + ocultos == len(modelos)


def test_q12_puestos_admite_tr_escritor():
    """q-12: PUESTOS y resolve aceptan el nombre nuevo sin error."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    assert "tr.escritor" in resolver.PUESTOS
    assert (
        resolver.resolve(
            assignments, "tr.escritor", document["ensemble_registry"]["backend_keys"]
        )["puesto"]
        == "tr.escritor"
    )


def test_q13_hydrogen_ba271_y_ba270_deprecated():
    """q-13: la alta real usa BA271 y reemplaza el registro obsoleto."""
    config = _config()
    registry = config["ensemble_registry"]["backend_keys"]
    assert registry["BA271"]["backend"] == "antigravity"
    assert registry["BA271"]["model"] == "gemini-4-hydrogen-medium"
    assert registry["BA270"]["status"] == "deprecated"
    assert registry["BA270"]["replaced_by"] == "BA271"
    assert "antigravity" in config["backends"]


def test_q14_canon_s8_esta_vigente():
    """q-14: la seccion 8 deja de estar condicionada a la integracion."""
    protocol = (
        ROOT / "docs" / "protocol" / "sistema_agnostico_celdas_y_lentes.md"
    ).read_text(encoding="utf-8")
    section = protocol.split("## 8. ", 1)[1].split("## ", 1)[0]
    assert "Estado: VIGENTE desde la integracion de WOT-2026-088q" in section
    assert "NO VIGENTE" not in section.split("Ordenes del usuario", 1)[0]


def test_q15_tr_revisor_alterna_cuenta_codex_agotada():
    """q-15: Codex (ahora revisor del TR) mantiene la norma de dos cuentas: salta la primera agotada (orden del usuario 2026-12-08)."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    candidates = assignments["tr.revisor"]["candidatos"][:2]
    assert len(candidates) == 2
    assert {candidate["cuenta"] for candidate in candidates} == {"codex", "gamsgo"}
    result = resolver.resolve(
        assignments,
        "tr.revisor",
        document["ensemble_registry"]["backend_keys"],
        cuentas_agotadas=candidates[0]["cuenta"],
    )
    assert result["candidato"] == candidates[1]


def test_q16_glm_completo_solo_por_nan():
    """q-16 enmendado (usuario 2026-12-04): GLM 5.3 completo solo por Nan."""
    config = _config()
    registry = config["ensemble_registry"]["backend_keys"]
    candidate_by_key = {
        candidate["backend_key"]: candidate
        for candidate in config["asignaciones"]["lentes_p34"]["candidatos"]
    }
    assert "BA272" not in registry
    assert "BA272" not in candidate_by_key
    assert registry["BA268"]["model"] == "nan/glm5.3"
    assert candidate_by_key["BA268"]["auto_select"] is False
    assert resolver.RISK_RESERVE_CHAIN == ("BA271", "BA268")
    assert set(resolver.PANEL_RESERVE_CHAINS) == {
        "im.lector",
        "im.verificador",
        "tr.lector",
        "tr.verificador",
    }
    assert (
        resolver.next_reserve(config["asignaciones"], registry, "riesgo", ["BA271"])[
            "candidato"
        ]["backend_key"]
        == "BA268"
    )


def test_q17_reserva_asistida_escribe_una_linea_y_no_repite_fallidos(tmp_path):
    """q-17: sugiere cero/una/todas las reservas y deja ledger solo al sugerir."""
    ledger = tmp_path / "reserve-receipts.jsonl"
    command = [
        sys.executable,
        "scripts/flight/resolver_asignacion.py",
        "--siguiente-reserva",
        "riesgo",
        "--constancia",
        str(ledger),
        "--motivo",
        "caida",
        "--json",
    ]
    first = subprocess.run(
        command, cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["candidato"]["backend_key"] == "BA271"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1

    second = subprocess.run(
        [*command, "--fallido", "BA271"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["candidato"]["backend_key"] == "BA268"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 2

    exhausted = subprocess.run(
        [
            *command,
            "--fallido",
            "BA271",
            "--fallido",
            "BA268",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert exhausted.returncode != 0
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 2

    assert (
        resolver.next_reserve(
            _config()["asignaciones"],
            _config()["ensemble_registry"]["backend_keys"],
            "tr.lector",
            ["BA273"],
            excluir_familias=["qwen"],
        )["candidato"]["backend_key"]
        == "BA259"
    )
    with pytest.raises(resolver.SinCandidatoError):
        resolver.next_reserve(
            _config()["asignaciones"],
            _config()["ensemble_registry"]["backend_keys"],
            "riesgo",
            [],
            excluir_familias=["gemini", "glm"],
        )


def test_ba258_is_absent_from_both_cell_candidate_chains():
    """Before: las celdas compartian la reserva qwen3.6.
    During: inspecciona las listas reales de candidatos de IM y TR.
    After: BA258 no puede entrar en ninguna cadena de composicion.
    """
    _document, assignments = resolver.load_declaration(CONFIG_PATH)
    for post in ("im.v1", "tr.revisor", "tr.subagentes", "lentes_p34"):
        keys = [
            candidate.get("backend_key")
            for candidate in assignments[post]["candidatos"]
        ]
        assert "BA258" not in keys


def test_missing_panel_candidate_key_names_path_and_key():
    """A paper key absent from candidates fails at the shared order reader."""
    config = _config()
    mutated = copy.deepcopy(config)
    mutated["asignaciones"]["lentes_p34"]["papeles"]["lector"] = ["BA-NO-DECLARADA"]
    with pytest.raises(resolver.AsignacionError, match="BA-NO-DECLARADA") as caught:
        resolver.resolve_panel_lentes_p34(
            mutated["asignaciones"],
            mutated["ensemble_registry"]["backend_keys"],
            "codex",
            "claude",
            celda="im",
        )
    assert "asignaciones.lentes_p34.papeles.lector" in str(caught.value)
    assert "asignaciones.lentes_p34.candidatos" in str(caught.value)


def test_reader_reservations_exhaust_without_crossing_verifier():
    """Exhausting reader paper raises without borrowing verifier candidates."""
    config = _config()
    mutated = copy.deepcopy(config)
    panel = mutated["asignaciones"]["lentes_p34"]
    panel["papeles"]["lector"] = ["BA273", "BA259"]
    with pytest.raises(resolver.SinCandidatoError) as caught:
        resolver.next_reserve(
            mutated["asignaciones"],
            mutated["ensemble_registry"]["backend_keys"],
            "im.lector",
            ["BA273", "BA259"],
        )
    assert "BA256" not in str(caught.value)
    assert "verificador" not in str(caught.value).casefold()


@pytest.mark.parametrize(
    ("started", "puestos"),
    [
        ("2026-12-04T23:59:59+01:00", ("tr.triador", "tr.revisor")),
        (TR_CUTOFF, ("tr.triador", "tr.escritor", "tr.revisor")),
    ],
)
def test_alta_tr_declara_escritor_solo_desde_el_corte(
    tmp_path, monkeypatch, capsys, started, puestos
):
    """El alta real (en simulacion) anade el escritor a la celda TR desde el corte."""
    monkeypatch.setenv(checker.STORE_ENV, str(tmp_path / "sin-almacen.sqlite"))
    registry = tmp_path / "session_registry.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    argv = [
        "alta",
        *("--registry", str(registry), "--by", "CO-prueba", "--reason", "prueba"),
        *("--code", "TR-900", "--role", "triaje", "--slot", "triaje-900"),
        *("--thread-id", "mcp:launch:tr900", "--started", started),
        *("--status", "PENDIENTE_ACK", "--celda-de", "tr"),
        *("--orden-message-id", UUID_D2, "--motivo", "prueba"),
        *(
            "--lentes-previstas",
            '["opencode|nan/qwen4-35b-a3b", "opencode|nan/deepseek-v4-flash"]',
        ),
    ]
    assert registry_ops.main(argv) == 0
    item = json.loads(capsys.readouterr().out)
    stored = item["celda_asignacion"]["resolucion"]["puestos"]
    assert set(stored) == set(puestos)
    etiquetas = {
        post: f"{stored[post]['familia']} {stored[post]['model']}" for post in puestos
    }
    cell = item["celda"]
    assert cell["triador"] == etiquetas["tr.triador"]
    assert cell["revisor"] == etiquetas["tr.revisor"]
    assert cell["revisor"].startswith("codex ")
    assert cell.get("escritor") == etiquetas.get("tr.escritor")
    if "tr.escritor" in puestos:
        assert cell["escritor"].startswith("claude ")
    assert json.loads(registry.read_text(encoding="utf-8")) == {"sessions": []}


def test_q18_ba261_nivel_medio_y_orden_triador_229k():
    """q-18: BA261 queda en nivel medio y conserva su orden dentro de TR."""
    MID_BA261 = "10782394-ab0e-4324-a228-897a54724c9b"  # noqa: N806
    MID_BA256 = "dd9e41c6-5ce5-4f8f-a3f7-19fa689583c5"  # noqa: N806
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    registry = document["ensemble_registry"]
    backend_keys = registry["backend_keys"]
    ba261 = backend_keys["BA261"]

    assert ba261["nivel"] == ba261["uso_maximo"] == ba261["nivel_max"] == "medio"
    assert ba261["niveles"] == ["medio"]
    assert ba261["esfuerzo"] == "maximo"
    assert ba261["acceso"] == "gratuito"
    assert ba261["presupuesto"] == "gratuito_limite"
    assert ba261["limite"] == 1000
    assert ba261["status"] == "active"
    assert ba261["backend"] == "opencode"
    assert ba261["model"] == "opencode/deepseek-v4.1-flash-free"
    assert MID_BA261 in ba261["nivel_decidido_por"]
    assert (
        registry["precios"]["BA261"]["nivel_decidido_por"]
        == ba261["nivel_decidido_por"]
    )

    triador = assignments["tr.triador"]
    assert len(triador["candidatos"]) == 6
    assert triador["candidatos"][0] == {
        "tipo": "t3_session",
        "familia": "claude",
        "nivel": "medio",
        "instanceId": "claudeAgent",
        "model": "claude-sonnet-5-6",
        "effort": "medium",
        "cuenta": "brabander",
    }
    assert triador["candidatos"][1] == {
        "tipo": "t3_session",
        "familia": "claude",
        "nivel": "medio",
        "instanceId": "claudeAgent",
        "model": "claude-sonnet-5",
        "effort": "high",
        "cuenta": "brabander",
        "orden": {"messageId": UUID_D2},
    }
    assert triador["candidatos"][2] == {
        "backend_key": "BA261",
        "orden": {"messageId": MID_BA261},
    }
    assert triador["candidatos"][3] == {
        "backend_key": "BA256",
        "orden": {"messageId": MID_BA256},
    }
    assert triador["candidatos"][4]["instanceId"] == "claudeAgent_alvarovans"
    assert triador["orden"] == {"messageId": MID_BA261}
    assert assignments["tr.escritor"] == triador

    resolved = resolver.resolve(assignments, "tr.triador", backend_keys)
    assert resolved["info"]["familia"] == "claude"
    assert resolved["candidato"]["instanceId"] == "claudeAgent"
    assert resolved["orden"] == MID_BA261
    assert assignments["tr.revisor"]["orden"]["messageId"].startswith("295188af")

    coverage = registry["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
        "backend_keys"
    ]
    assert coverage == resolver.derive_eligible(assignments, document)
    assert "BA261" in coverage

    assert ba261["contexto"] == {
        "ventana": 200000,
        "salto": 170000,
        "salida_max": 32000,
    }
    assert len(backend_keys) == 85
    assert sum("contexto" in value for value in backend_keys.values()) == 1

    mutated = copy.deepcopy(ba261)
    mutated["nivel"] = "base"
    with pytest.raises(AssertionError):
        assert (
            mutated["nivel"] == mutated["uso_maximo"] == mutated["nivel_max"] == "medio"
        )
