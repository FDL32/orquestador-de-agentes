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


def test_z09_alta_mide_desde_tr_revisor(monkeypatch, tmp_path):
    """El triaje usa la instancia del revisor, no la del triador."""
    store = sqlite3.connect(tmp_path / "state.sqlite")
    store.execute(
        "CREATE TABLE orchestration_v2_projection_threads "
        "(thread_id TEXT PRIMARY KEY, deleted_at TEXT, payload_json TEXT, "
        "provider_instance_id TEXT)"
    )
    store.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?)",
        ("thread-z", None, "{}", "claudeAgent"),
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

    monkeypatch.setattr(checker, "_store_lookup", lookup)
    session = {"role": "triaje", "code": "TR-z", "threadId": "thread-z"}
    messages = []
    assert checker.check_alta_cuenta(
        session, CONFIG_PATH, tmp_path / "unused", messages.append
    ) in {
        "coincide",
        "refugio",
        "no-coincide",
        # Tras la inversion (orden 295188af) el revisor TR es codex (backend_key,
        # sin t3_session): hasta que IM-446 derive los esperados de toda la lista
        # (hallazgo H1) la medicion queda "no-medida"; IM-446 reemplaza esta asercion.
        "no-medida",
    }
    assert not any("sin instanceId para tr.triador" in message for message in messages)
    store.close()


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
        if path.name == "sistema_agnostico_celdas_y_lentes.md":
            findings = [
                line
                for line in findings
                if not line.startswith(
                    ("| Dirige la celda |", "| Revisor de la celda,")
                )
            ]
        if path.name == "vuelo_pilares.md":
            findings = [line for line in findings if not line.startswith("| P35 |")]
        if path.name == "vista_TR.md":
            findings = [line for line in findings if not line.startswith("| P35 |")]
        assert findings == [], f"literal fuera de vista derivada en {path}: {findings}"

    mutant = tmp_path / "mutant.md"
    mutant.write_text(
        surfaces[2].read_text(encoding="utf-8") + "\ntr.triador = gpt-5.6-luna\n",
        encoding="utf-8",
    )
    assert _outside_markers(mutant)
