"""Controles de identidad y compatibilidad TR de WOT-2026-088z."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.flight import (
    check_cell_conformance as checker,
    registry_ops,
    resolver_asignacion as resolver,
)


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".agent" / "config" / "agents.json"
TR_CUTOFF = "2026-12-05T00:00:00+01:00"


def _config() -> dict:
    """Carga la declaracion real del panel."""
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _tr_session(cell: dict, started: str = TR_CUTOFF) -> dict:
    """Construye una sesion TR minima con frontera explicita."""
    return {"role": "triaje", "started": started, "celda": cell}


def _tr_declaration() -> dict:
    """Devuelve una declaracion legacy minima para las celdas hashadas."""
    return {
        "tr": {
            "triador": re.compile(r"deepseek-v4-flash"),
            "escritor": re.compile(r"gpt[-. ]5[.]6[-. ]luna"),
            "revisor": re.compile(r"claude-sonnet-5"),
            "cuenta": {"preferente": "alvarovans", "refugio": "brabander"},
        }
    }


def test_z01_tr_escritor_es_alias_de_la_misma_resolucion():
    """El alias y el canonico comparten la fuente de resolucion."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    keys = document["ensemble_registry"]["backend_keys"]
    canonical = resolver.resolve(assignments, "tr.triador", keys)
    alias = resolver.resolve(assignments, "tr.escritor", keys)
    assert resolver.PUESTO_ALIASES["tr.escritor"] == "tr.triador"
    assert (
        canonical["info"]["backend_key"],
        canonical["info"]["familia"],
        canonical["orden"],
    ) == (
        alias["info"]["backend_key"],
        alias["info"]["familia"],
        alias["orden"],
    )


def test_z02_z06_barrera_de_divergencia_y_forma_actual():
    """La duplicidad actual es valida, pero una mutacion divergente falla cerrado."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    keys = document["ensemble_registry"]["backend_keys"]
    resolver.resolve(assignments, "tr.escritor", keys)
    mutant = copy.deepcopy(assignments)
    mutant["tr.escritor"]["candidatos"] = list(mutant["tr.escritor"]["candidatos"])[
        ::-1
    ]
    with pytest.raises(resolver.AsignacionError, match="alias divergente"):
        resolver.resolve(mutant, "tr.escritor", keys)


def test_z02_z06_barrera_detecta_divergencia_de_orden_sola():
    """Una divergencia aislada de orden entre alias y canonico falla cerrado."""
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    keys = document["ensemble_registry"]["backend_keys"]
    resolver.resolve(assignments, "tr.escritor", keys)

    mutant = copy.deepcopy(assignments)
    assert mutant["tr.escritor"]["candidatos"] == mutant["tr.triador"]["candidatos"]
    assert mutant["tr.escritor"]["orden"] == mutant["tr.triador"]["orden"]
    mutant["tr.escritor"]["orden"] = {
        "messageId": "00000000-0000-0000-0000-000000000000"
    }

    with pytest.raises(resolver.AsignacionError, match="alias divergente"):
        resolver.resolve(mutant, "tr.escritor", keys)


@pytest.mark.parametrize("started", ["2026-12-04T23:59:59+01:00", TR_CUTOFF])
def test_z03_z05_celdas_tr_historica_y_vigente_conformes(started):
    """Los recibos congelados de dos y tres puestos siguen siendo aceptados."""
    cell, receipt = registry_ops._hashed_cell(
        CONFIG_PATH,
        "tr",
        "5e1a9d97-fe97-4aae-8bc9-4510de7ba131",
        "test-z",
        started=started,
    )
    session = _tr_session(cell, started)
    session["celda_asignacion"] = receipt
    assert checker._hashed_session_conforms(session, "tr", CONFIG_PATH)


def _fake_store(tmp_path, provider_instance_id):
    """Antes: tmp_path es un directorio limpio. Durante: crea un almacen T3
    minimo con UN hilo cuyo provider_instance_id es el dado. Despues: devuelve
    el (store, lookup) listo para monkeypatch de ``_store_lookup``."""
    store = sqlite3.connect(tmp_path / "state.sqlite")
    store.execute(
        "CREATE TABLE orchestration_v2_projection_threads "
        "(thread_id TEXT PRIMARY KEY, deleted_at TEXT, payload_json TEXT, "
        "provider_instance_id TEXT)"
    )
    store.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?)",
        ("thread-z", None, "{}", provider_instance_id),
    )
    store.commit()

    def lookup(_path):
        def row(thread_id):
            value = store.execute(
                "SELECT thread_id, deleted_at, payload_json, provider_instance_id "
                "FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            return (
                dict(
                    zip(
                        (
                            "thread_id",
                            "deleted_at",
                            "payload_json",
                            "provider_instance_id",
                        ),
                        value,
                        strict=True,
                    )
                )
                if value
                else None
            )

        return store, row, lambda _thread_id: False

    return store, lookup


# Candidatos sinteticos por rol: el test fija ELLOS y su orden, no el panel vivo.
_CANDIDATOS_Z09 = {
    # Sin t3_session: solo cotejo por backend, sin jerarquia titular/refugio.
    "triaje": [{"backend_key": "Z-CODEX"}, {"backend_key": "Z-OPENCODE"}],
    # El ultimo t3_session es el refugio; la reserva por backend va detras.
    "implantacion": [
        {"tipo": "t3_session", "instanceId": "claudeAgent_alvarovans"},
        {"tipo": "t3_session", "instanceId": "claudeAgent"},
        {"backend_key": "Z-OPENCODE"},
    ],
}


def _panel_z09(tmp_path, role):
    """Antes: ``role`` tiene candidatos en ``_CANDIDATOS_Z09``. Durante: los
    cuelga del puesto que el comprobador asigna al rol, sin fijarlo aqui.
    Despues: devuelve la ruta de un agents.json minimo e independiente."""
    path = tmp_path / "agents-z09.json"
    document = {
        "ensemble_registry": {
            "backend_keys": {
                "Z-CODEX": {"backend": "codex"},
                "Z-OPENCODE": {"backend": "opencode"},
            }
        },
        "asignaciones": {
            checker.ALTA_ACCOUNT_POSTS[role]: {"candidatos": _CANDIDATOS_Z09[role]}
        },
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("role", "provider_instance_id", "expected"),
    [
        # Las dos cuentas de codex ALTERNAN por consumo (no es jerarquia
        # titular/refugio): ambas deben dar "coincide" via el mismo backend "codex"
        # (exacto o con sufijo de instancia).
        ("triaje", "codex", "coincide"),
        ("triaje", "codex_e402540e-2540-42c0-a95a-9ab7f35d08af", "coincide"),
        ("triaje", "mistral", "no-coincide"),
        ("triaje", "opencode", "coincide"),
        ("implantacion", "claudeAgent_alvarovans", "coincide"),
        ("implantacion", "claudeAgent", "refugio"),
        ("implantacion", "opencode", "coincide"),
        ("implantacion", "mistral", "no-coincide"),
    ],
)
def test_z09_alta_mide_desde_el_director_con_asercion_exacta(
    monkeypatch, tmp_path, role, provider_instance_id, expected
):
    """check_alta_cuenta distingue titular/refugio/no-coincide, no un floor set.

    A2 (CO-283): cada caso tiene un resultado EXACTO (no ``in {...}``). Cubre
    un puesto con solo candidatos por backend (codex con dos cuentas) y otro
    con titular, refugio y reserva opencode. La declaracion es sintetica: que
    cuenta es refugio lo fija el test, no el orden del panel vivo.
    """
    store, lookup = _fake_store(tmp_path, provider_instance_id)
    monkeypatch.setattr(checker, "_store_lookup", lookup)
    session = {"role": role, "code": "Z-test", "threadId": "thread-z"}
    messages = []
    result = checker.check_alta_cuenta(
        session, _panel_z09(tmp_path, role), tmp_path / "unused", messages.append
    )
    assert result == expected
    store.close()


def test_a4_orden_del_lector_coincide_con_el_panel():
    """El orden del lector no diverge del orden declarado en ``papeles``.

    La prueba ata la declaracion del panel a las superficies de candidatos para
    que una inversion del orden quede en rojo en vez de divergir en silencio.
    """
    assignments = _config()["asignaciones"]
    lector_order = tuple(assignments["lentes_p34"]["papeles"]["lector"])
    tracked = set(lector_order)
    for puesto in ("im.v1", "lentes_p34", "tr.revisor"):
        candidate_keys = [
            c.get("backend_key") for c in assignments[puesto]["candidatos"]
        ]
        relative = [key for key in candidate_keys if key in tracked]
        assert relative == list(lector_order), (
            f"{puesto}: orden relativo {relative} != papeles.lector {lector_order}"
        )


def test_a3_pool_de_alias_coincide_con_el_canonico():
    """_pool_for_result sobre tr.escritor es identico al de tr.triador.

    A3 (CO-283): ``_pool_for_result`` leia ``assignments[args.puesto]`` (el
    alias), mientras ``resolve`` ya redirige al canonico via
    ``_canonical_post``; podian divergir. Ahora ambos puestos deben producir
    el MISMO pool.
    """
    document, assignments = resolver.load_declaration(CONFIG_PATH)
    backend_keys = document["ensemble_registry"]["backend_keys"]

    class _Args:
        nivel = None
        excluir_familia = ()
        cuentas_agotadas = ""
        cuenta = None

    pools = {}
    for puesto in ("tr.triador", "tr.escritor"):
        args = _Args()
        args.puesto = puesto
        result = resolver.resolve(assignments, puesto, backend_keys)
        pools[puesto] = resolver._pool_for_result(
            assignments, backend_keys, args, result
        )
    assert pools["tr.escritor"] == pools["tr.triador"]


def test_z04_vistas_derivadas_frescas():
    """Las vistas derivadas permanecen sincronizadas con el panel."""
    for script in (
        "scripts/flight/render_asignaciones.py",
        "scripts/flight/check_pilares_views_fresh.py",
    ):
        result = subprocess.run(
            [sys.executable, script, "--check"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr


def _outside_markers(path: Path) -> list[str]:
    """Devuelve literales TR/modelo fuera de bloques derivados."""
    literals = (
        "tr.triador",
        "tr.escritor",
        "tr.revisor",
    )
    inside = False
    findings = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if "ASIGNACIONES:BEGIN" in line:
            inside = True
        elif "ASIGNACIONES:END" in line:
            inside = False
        elif not inside and any(literal in line.casefold() for literal in literals):
            findings.append(line)
    return findings


def test_z07_z08_panel_literals_are_derived_and_mutant_is_detected(tmp_path):
    """Las cuatro superficies no introducen nomenclatura TR fuera de vistas."""
    surfaces = (
        ROOT / "docs/protocol/sistema_agnostico_celdas_y_lentes.md",
        ROOT / ".agent/rules/common/vuelo_pilares.md",
        ROOT / "prompts/vuelo_pilares_views/vista_TR.md",
        ROOT / "prompts/vuelo_pilares_templates/MANIFIESTO_ARRANQUE_ROLES.md",
    )
    for path in surfaces:
        findings = _outside_markers(path)
        assert findings == [], f"literal fuera de vista derivada en {path}: {findings}"

    mutant = tmp_path / "mutant.md"
    mutant.write_text(
        surfaces[2].read_text(encoding="utf-8") + "\ntr.triador = gpt-5.6-luna\n",
        encoding="utf-8",
    )
    assert _outside_markers(mutant)


def test_z07_z08_control_positivo_detecta_literal_tr_fuera_del_bloque(tmp_path):
    """Un literal tr.* fuera del bloque derivado sigue detectandose."""
    surface = ROOT / "prompts/vuelo_pilares_views/vista_TR.md"
    mutant = tmp_path / "vista_TR_mutada.md"
    mutant.write_text(
        surface.read_text(encoding="utf-8") + "\ntr.escritor = literal nuevo\n",
        encoding="utf-8",
    )
    assert _outside_markers(mutant) == ["tr.escritor = literal nuevo"]
