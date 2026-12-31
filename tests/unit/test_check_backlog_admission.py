"""Tests del Backlog Admission Guard (WOT-2026-054m).

Contrato: bloque T-054M-001 de `<destino>/.agent/planning/ticket_contracts.md`
(status: frozen). Cobertura por DoD:
- D1: CLI, exit 0/1/2, denominadores publicados, --json, --recibo-file.
- D2: trigger mecanico anclado a forma de fila y a la revision PADRE.
- D3: recibo contrastado fail-closed + LIMIT de superficies externas.
- D4: veredictos mecanicos; id-solo-en-archive y edicion que preserva el id
  NO disparan; renumeracion SI.
- D5: --revalidate mismo corpus verde / corpus cambiado rojo.
- D6: ALTA_CONCURRENTE determinista (reintroduccion con recibo propio;
  solape de superficies EXIGE corpus no re-derivado; sin solape ->
  RECIBO_INCOHERENTE).
- D7: cableado en closeout (SKIP nombrado sin origin/sin backlog) y
  PROPAGACION del rechazo a run_preflight_check(closeout_mode=True).

Repos git REALES en tmp_path (patron init_git_repo de
tests/test_pre_handoff_guard.py); subprocess de git NUNCA mockeado (D8).
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import pytest
from scripts import (
    backlog_db_compare as bdc,
    census_dogfooding_narrative,
    check_backlog_admission as cba,
    check_distributable_planning_clean,
    check_guard_wiring,
    check_push_authority as cpa,
    prefix_resolver,
    session_closeout,
    validate_batch_dag,
)
from scripts.flight import (
    check_latido_alert_wiring,
    check_pilares_views_fresh,
    close_pipeline,
    cola_apta,
    flight_stall_check,
    registry_ops,
)
from scripts.prepush_check import run_backlog_admission_check


FICHA_CARRIL_CONFORME = (
    "redactada_por: co\n"
    "carril: E\n"
    "| Clausula | Estado | Evidencia |\n"
    "|---|---|---|\n" + "".join(f"| L{i} | cumple | medida |\n" for i in range(1, 11))
)


_REPO_ROOT = Path(__file__).resolve().parents[2]
_REASON_277D = (
    "FLT ya en tope L2 (8); se abre ficha hija WOT-2026-277d "
    "dependiente de WOT-2026-277b"
)
_REASON_058N = "WOT-2026-058n (deuda ya declarada, no 277c)"

# Matriz unica de consumidores estrictos censados por WOT-2026-277b. Los
# consumidores inline usan ``attribute`` para nombrar el call-site real y
# ``legacy_patterns``/``current_patterns`` para comprobar que la ampliacion
# llego al codigo productivo. Las entradas fuera de alcance se mantienen aqui
# para que b-06 falle ante una divergencia silenciosa, sin importar sus modulos.
STRICT_ID_CONSUMERS = (
    {
        "module": "scripts.check_backlog_admission",
        "attribute": "ID_RE",
        "regex": cba.ID_RE,
        "match": "fullmatch",
        "accepted": ("WOT-2026-275", "WOT-2026-089z", "WOT-2026-089za"),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/check_backlog_admission.py",
        "legacy_patterns": (r"\d{2,3}[a-z]?\b",),
        "current_patterns": (r"\d{2,3}[a-z]{0,2}\b",),
    },
    {
        "module": "scripts.prefix_resolver",
        "attribute": "TICKET_ID_RE",
        "regex": prefix_resolver.TICKET_ID_RE,
        "match": "fullmatch",
        "accepted": ("WOT-2026-275", "WOT-2026-089z", "WOT-2026-089za"),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/prefix_resolver.py",
        "legacy_patterns": (r"\d{3}[a-z]$",),
        "current_patterns": (r"\d{3}[a-z]{0,2}$",),
    },
    {
        "module": "scripts.flight.cola_apta",
        "attribute": "DEPENDENCY_RE",
        "regex": cola_apta.DEPENDENCY_RE,
        "match": "fullmatch",
        "accepted": ("WOT-2026-275", "WOT-2026-089z", "WOT-2026-089za"),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/flight/cola_apta.py",
        "legacy_patterns": (r"\d+[a-z]?",),
        "current_patterns": (r"\d+[a-z]{0,2}",),
    },
    {
        "module": "scripts.flight.cola_apta",
        "attribute": "SLOT_TICKET_RE",
        "regex": cola_apta.SLOT_TICKET_RE,
        "match": "fullmatch",
        "accepted": ("275", "089z", "089za"),
        "rejected": ("089zab",),
        "source": _REPO_ROOT / "scripts/flight/cola_apta.py",
        "legacy_patterns": (r"\d{3}[a-z]",),
        "current_patterns": (r"\d{3}[a-z]{0,2}",),
    },
    {
        "module": "scripts.flight.cola_apta",
        "attribute": "BRIEF_TICKET_RE",
        "regex": cola_apta.BRIEF_TICKET_RE,
        "match": "search",
        "accepted": (
            "BRIEF_IM453_WOT-2026-275_",
            "BRIEF_IM453_WOT-2026-089z_",
            "BRIEF_IM453_WOT-2026-089za_",
        ),
        "rejected": ("BRIEF_IM453_WOT-2026-089zab_",),
        "source": _REPO_ROOT / "scripts/flight/cola_apta.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"\d{3}[a-z]{0,2}",),
    },
    {
        "module": "scripts.flight.close_pipeline",
        "attribute": "_run_obligations_barrier.backlog_ref fullmatch",
        "regex": None,
        "match": "production-call",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/flight/close_pipeline.py",
        "legacy_patterns": (r"-[0-9]+[a-z]?",),
        "current_patterns": (r"-[0-9]+[a-z]{0,2}",),
    },
    {
        "module": "scripts.check_guard_wiring",
        "attribute": "_TICKET",
        "regex": check_guard_wiring._TICKET,
        "match": "fullmatch",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/check_guard_wiring.py",
        "legacy_patterns": (r"\d{3}[a-z]",),
        "current_patterns": (r"\d{3}[a-z]{0,2}",),
    },
    {
        "module": "scripts.check_guard_wiring",
        "attribute": "_TICKET_ANYWHERE",
        "regex": check_guard_wiring._TICKET_ANYWHERE,
        "match": "search",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/check_guard_wiring.py",
        "legacy_patterns": (r"\d{3}[a-z]",),
        "current_patterns": (r"\d{3}[a-z]{0,2}",),
    },
    {
        "module": "scripts.flight.check_latido_alert_wiring",
        "attribute": "_parity_fields_valid.expiry fullmatch",
        "regex": None,
        "match": "production-call",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/flight/check_latido_alert_wiring.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"\d{3}[a-z]{0,2}",),
    },
    {
        "module": "scripts.preflight_flight",
        "attribute": "_find_ticket_row.ticket_re",
        "regex": None,
        "match": "source-call-site",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/preflight_flight.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"[A-Z]{2,4}-\d{4}-\d{3}[a-z]{0,2}",),
    },
    {
        "module": "scripts.flight.registry_ops",
        "attribute": "TICKET_RE",
        "regex": registry_ops.TICKET_RE,
        "match": "fullmatch",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/flight/registry_ops.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"(?:WOT|WT)-\d{4}-\d+[a-z]{0,2}",),
    },
    {
        "module": "scripts.flight.registry_ops",
        "attribute": "BRIEF_TICKET_RE",
        "regex": registry_ops.BRIEF_TICKET_RE,
        "match": "search",
        "accepted": ("BRIEF_IM453_WOT-2026-089za_",),
        "rejected": ("BRIEF_IM453_WOT-2026-089zab_",),
        "source": _REPO_ROOT / "scripts/flight/registry_ops.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"BRIEF_IM\d+_(?:(?:WOT|WT)-\d{4}-)?(\d+[a-z]{0,2})_",),
    },
    {
        "module": "scripts.census_dogfooding_narrative",
        "attribute": "TICKET_RE",
        "regex": census_dogfooding_narrative.TICKET_RE,
        "match": "search",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/census_dogfooding_narrative.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"\b(?:[A-Z]{2,3})-\d{4}-\d{3}[a-z]{0,2}\b",),
    },
    {
        "module": "scripts.census_dogfooding_narrative",
        "attribute": "CODE_COMMENT_ANCHOR_RE",
        "regex": census_dogfooding_narrative.CODE_COMMENT_ANCHOR_RE,
        "match": "search",
        "accepted": ("# WOT-2026-089za:",),
        "rejected": ("# WOT-2026-089zab:",),
        "source": _REPO_ROOT / "scripts/census_dogfooding_narrative.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"^\s*#\s*(?:[A-Z]{2,3})-\d{4}-\d{3}[a-z]{0,2}\s*:",),
    },
    {
        "module": "scripts.session_closeout",
        "attribute": "TICKET_ID_FILENAME_RE",
        "regex": re.compile(r"(?i)(?:[A-Z]{2,3}|PLAN)[_-]\d{4}[_-]\d{3}[a-z]?"),
        "scope": "lax-no-change",
        "match": "search",
        "accepted": ("WOT_2026_089za", "WOT_2026_089zab"),
        "rejected": (),
        "source": Path(session_closeout.__file__),
        "legacy_patterns": (r"\d{3}[a-z]?",),
    },
    {
        "module": "scripts.validate_batch_dag",
        "attribute": "_TICKET_CELL_RE",
        "regex": validate_batch_dag._TICKET_CELL_RE,
        "match": "fullmatch",
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/validate_batch_dag.py",
        "legacy_patterns": (r"\d{3}[a-z]?",),
        "current_patterns": (r"[A-Z]{2,4}-\d{4}-\d{3}[a-z]{0,2}",),
    },
    {
        "module": "scripts.check_distributable_planning_clean",
        "attribute": "REAL_CONTRACT_RE",
        "regex": check_distributable_planning_clean.REAL_CONTRACT_RE,
        "match": "search",
        "accepted": ("# WOT-2026-089za titulo",),
        "rejected": ("# WOT-2026-089zab titulo",),
        "source": _REPO_ROOT / "scripts/check_distributable_planning_clean.py",
        "legacy_patterns": (r"\d+[a-z]?",),
        "current_patterns": (r"^#{1,6}\s+([A-Z]{2,4}-\d{4}-\d+[a-z]{0,2})\b",),
    },
    {
        "module": "scripts.check_ghost_ticket_ids",
        "attribute": "_TICKET_RE / _ROW_RE",
        "regex": None,
        "scope": "out-of-scope",
        "reason": _REASON_058N,
        "source": _REPO_ROOT / "scripts/check_ghost_ticket_ids.py",
        "legacy_patterns": (r"\b(WOT-\d{4}-\d{3}[a-z])\b",),
    },
    {
        "module": "tests.unit.test_install_agent_system",
        "attribute": "leaked WOT contract scan",
        "regex": re.compile(r"^##\s+WOT-\d{4}-\d+[a-z]?", re.MULTILINE),
        "match": "search",
        "scope": "lax-no-change",
        "accepted": (
            "## WOT-2026-275 titulo",
            "## WOT-2026-089z titulo",
            "## WOT-2026-089za titulo",
            "## WOT-2026-089zab titulo",
        ),
        "rejected": (),
        "source": _REPO_ROOT / "tests/unit/test_install_agent_system.py",
        "legacy_patterns": (r"WOT-\d{4}-\d+[a-z]?",),
    },
    {
        "module": "scripts.flight.check_pilares_views_fresh",
        "attribute": "deuda WOT fullmatch",
        "regex": None,
        "match": "production-call",
        "current_patterns": (r"WOT-\d{4}-\d{3}[a-z]{1,2}",),
        "accepted": ("WOT-2026-089za",),
        "rejected": ("WOT-2026-089zab",),
        "source": _REPO_ROOT / "scripts/flight/check_pilares_views_fresh.py",
        "legacy_patterns": (r"WOT-\d{4}-\d{3}[a-z]",),
    },
    {
        "module": "scripts.flight.flight_stall_check",
        "attribute": "_im_tr_ticket.slot search",
        "regex": None,
        "match": "production-call",
        "current_patterns": (r"(?<!\d)(\d{3}[a-z]{1,2})(?![a-z0-9])",),
        "accepted": ("089za",),
        "rejected": ("089zab",),
        "source": _REPO_ROOT / "scripts/flight/flight_stall_check.py",
        "legacy_patterns": (r"(?<!\d)(\d{3}[a-z])(?![a-z0-9])",),
    },
)


def _ob_backlog_ref_is_valid(monkeypatch, reference: str) -> bool:
    """Exercise the production OB barrier with one candidate backlog reference."""
    rows = [{"id": "OB-1", "backlog_ref": reference}]
    monkeypatch.setattr(close_pipeline.od, "resolve_registro", lambda _root: "record")
    monkeypatch.setattr(close_pipeline.od, "read_rows", lambda _record: rows)
    monkeypatch.setattr(close_pipeline.od, "validate_rows", lambda _rows: [])
    monkeypatch.setattr(
        close_pipeline.od,
        "normalized_state",
        lambda _row: "PENDIENTE",
    )
    monkeypatch.setattr(
        close_pipeline.od,
        "measure_conditions",
        lambda *_args: (set(), set()),
    )
    context = close_pipeline.PhaseContext(
        project_root=Path("."),
        motor_root=Path("."),
        pipeline_id="WOT-2026-277b",
        state_path=Path("state.json"),
        repo_roots={},
    )
    result = close_pipeline._run_obligations_barrier(
        context,
        {"cierre_vuelo": True},
    )
    return result["verdict"] == "GREEN"


def _d01_d02_activity_tree(tmp_path: Path, debt: str, *, with_followup: bool) -> Path:
    docs = tmp_path / ".agent" / "rules" / "common"
    docs.mkdir(parents=True)
    target = docs / "activity.md"
    lines = [
        "<"
        + "!-- ACTIVIDAD: "
        + f"A-01 | derivar el latido | PARCIAL | dueno=aqui | programa=ninguno | control=ninguno | deuda={debt} -->"
    ]
    if with_followup:
        lines.append("procedimiento real tras el ancla")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return tmp_path


def test_277d_d01_debt_fullmatch_accepts_two_letters(tmp_path: Path) -> None:
    """d-01: ampliado, fullmatch acepta sufijo de dos letras en PARCIAL."""
    root = _d01_d02_activity_tree(tmp_path, "WOT-2026-089za", with_followup=True)
    result = check_pilares_views_fresh.activity_anchor_index(root)
    assert result["A-01"]["deuda"] == "WOT-2026-089za"


@pytest.mark.parametrize("debt", ("WOT-2026-089zab", "WOT-2026-275"))
def test_277d_d02_debt_fullmatch_rejects_three_and_zero_letters(
    tmp_path: Path, debt: str
) -> None:
    """d-02: fail-closed ante 3+ letras; sin regresion de dominio en 0 letras."""
    root = _d01_d02_activity_tree(tmp_path, debt, with_followup=False)
    with pytest.raises(ValueError, match=r"R4.*activity\.md:1"):
        check_pilares_views_fresh.activity_anchor_index(root)


def test_277d_d03_im_tr_ticket_accepts_two_letter_slot() -> None:
    """d-03: ampliado, _im_tr_ticket deriva un slot de dos letras."""
    assert flight_stall_check._im_tr_ticket({"slot": "089za"}) == "WOT-2026-089za"


@pytest.mark.parametrize("slot", ("089zab", "275"))
def test_277d_d04_im_tr_ticket_rejects_three_and_zero_letters(slot: str) -> None:
    """d-04: fail-closed ante 3+ letras; sin regresion de dominio en 0 letras."""
    assert flight_stall_check._im_tr_ticket({"slot": slot}) is None


def _consumer_match(entry: dict, value: str):
    """Apply the declared matcher shape for a named regex consumer."""
    regex = entry["regex"]
    if entry["match"] == "fullmatch":
        return regex.fullmatch(value)
    return regex.search(value)


def test_277b_b01_id_re_accepts_two_letters():
    """b-01: ID_RE accepts a two-letter suffix."""
    assert cba.ID_RE.fullmatch("WOT-2026-089za")


def test_277b_b02_id_re_rejects_three_letters():
    """b-02: ID_RE rejects a three-letter suffix fail-closed."""
    assert cba.ID_RE.fullmatch("WOT-2026-089zab") is None


def test_277b_b03_id_re_keeps_suffixless_ids():
    """b-03: ID_RE keeps accepting a suffixless current ticket."""
    assert cba.ID_RE.fullmatch("WOT-2026-275")


def test_277b_b04_prefix_resolver_accepts_zero_one_two_and_rejects_three():
    """b-04: WOT-2026-050c expanded the contract to zero, one, or two letters."""
    assert prefix_resolver.TICKET_ID_RE.fullmatch("WOT-2026-275")
    assert prefix_resolver.TICKET_ID_RE.fullmatch("WOT-2026-089z")
    assert prefix_resolver.TICKET_ID_RE.fullmatch("WOT-2026-089za")
    assert prefix_resolver.TICKET_ID_RE.fullmatch("WOT-2026-089zab") is None


@pytest.mark.parametrize(
    ("reference", "expected"),
    (("WOT-2026-089za", True), ("WOT-2026-089zab", False)),
)
def test_277b_b05_close_pipeline_ob_backlog_ref(
    monkeypatch, reference: str, expected: bool
):
    """b-05: the production OB backlog_ref matcher has the same boundary."""
    assert _ob_backlog_ref_is_valid(monkeypatch, reference) is expected


def _assert_legacy_pattern_gone(
    entry: dict, source: str, source_without_current: str
) -> None:
    """legacy_patterns must vanish once amplified, or stay put when deferred."""
    deferred = entry.get("scope") in ("out-of-scope", "lax-no-change")
    for pattern in entry["legacy_patterns"]:
        if deferred:
            assert pattern in source, f"censo fuera de alcance perdido: {entry}"
        else:
            assert pattern not in source_without_current, (
                f"consumidor estricto legacy sin ampliar: "
                f"{entry['module']}:{entry['attribute']}"
            )


def _assert_lax_no_change(entry: dict) -> None:
    """A lax detector must still recognize every accepted suffix length."""
    for value in entry["accepted"]:
        assert _consumer_match(entry, value), (
            f"detector lax deja de reconocer {value}: "
            f"{entry['module']}:{entry['attribute']}"
        )


def _assert_amplified_consumer(entry: dict, source: str) -> None:
    """An in-scope consumer must carry the widened pattern and behave accordingly."""
    for pattern in entry["current_patterns"]:
        assert pattern in source, (
            f"consumidor sin patron ampliado: {entry['module']}:{entry['attribute']}"
        )
    if entry["regex"] is None:
        return
    for value in entry["accepted"]:
        assert _consumer_match(entry, value), (
            f"no acepta {value}: {entry['module']}:{entry['attribute']}"
        )
    for value in entry["rejected"]:
        assert _consumer_match(entry, value) is None, (
            f"acepta 3+ letras {value}: {entry['module']}:{entry['attribute']}"
        )


def _assert_consumer_entry(entry: dict) -> None:
    """Check one STRICT_ID_CONSUMERS row against its declared scope."""
    source = entry["source"].read_text(encoding="utf-8")
    source_without_current = source
    for pattern in entry.get("current_patterns", ()):
        source_without_current = source_without_current.replace(pattern, "")
    _assert_legacy_pattern_gone(entry, source, source_without_current)
    scope = entry.get("scope")
    if scope == "out-of-scope":
        assert entry["reason"] in (_REASON_277D, _REASON_058N)
        return
    if scope == "lax-no-change":
        _assert_lax_no_change(entry)
        return
    _assert_amplified_consumer(entry, source)


def test_277b_b06_consumer_matrix_has_no_silent_divergence(monkeypatch):
    """b-06: every censused consumer is widened, deferred with cause, or lax-no-change."""
    in_scope = [
        entry
        for entry in STRICT_ID_CONSUMERS
        if entry.get("scope") not in ("out-of-scope", "lax-no-change")
    ]
    out_of_scope = [
        entry for entry in STRICT_ID_CONSUMERS if entry.get("scope") == "out-of-scope"
    ]
    lax_no_change = [
        entry for entry in STRICT_ID_CONSUMERS if entry.get("scope") == "lax-no-change"
    ]
    assert len(in_scope) == 18
    assert len(out_of_scope) == 1
    assert len(lax_no_change) == 2
    for entry in STRICT_ID_CONSUMERS:
        _assert_consumer_entry(entry)
    assert _ob_backlog_ref_is_valid(monkeypatch, "WOT-2026-089za")
    assert not _ob_backlog_ref_is_valid(monkeypatch, "WOT-2026-089zab")
    fields = [
        "fuente: check_latido_alert_wiring.py:659",
        "dueno: WOT-2026-277b",
        "fecha de alta: 2026-12-08",
        "caducidad o ticket de promocion: WOT-2026-089za",
    ]
    assert check_latido_alert_wiring._parity_fields_valid(fields)
    fields[-1] = "caducidad o ticket de promocion: WOT-2026-089zab"
    assert not check_latido_alert_wiring._parity_fields_valid(fields)


@pytest.mark.parametrize(
    "candidate_id",
    ("WOT-2026-275", "WOT-2026-089z", "WOT-2026-089za"),
)
def test_277b_b07_admission_accepts_zero_one_two_letters(candidate_id: str):
    """b-07 positive cases: the real receipt identity check accepts 0/1/2."""
    issues = cba._check_recibo_identity(
        {
            "recibo_version": cba.RECIBO_VERSION,
            "candidato_id": candidate_id,
            "candidato_contenido_sha": "sha256",
        }
    )
    assert "candidato_id no canonico" not in issues


def test_277b_b07_admission_rejects_three_letters():
    """b-07 negative case: the real receipt identity check rejects 3 letters."""
    issues = cba._check_recibo_identity(
        {
            "recibo_version": cba.RECIBO_VERSION,
            "candidato_id": "WOT-2026-089zab",
            "candidato_contenido_sha": "sha256",
        }
    )
    assert "candidato_id no canonico" in issues


@pytest.mark.parametrize(
    "candidate_id",
    ("W-2026-275za", "WOT-26-275za", "WOT_2026-275za"),
)
def test_277b_negative_control_keeps_other_invalid_ids_rejected(candidate_id: str):
    """CO-285: suffix widening does not loosen unrelated invalid forms."""
    assert cba.ID_RE.fullmatch(candidate_id) is None
    assert prefix_resolver.TICKET_ID_RE.fullmatch(candidate_id) is None


def test_146s_p01_persiste_veredicto_rc_huella(tmp_path):
    """The canonical helper writes a conforming, self-hashed receipt."""
    ficha = tmp_path / "FICHA.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    huella = cba.persistir_admision_recibo(ficha, "conforme", 0)
    texto = ficha.read_text(encoding="utf-8")
    assert texto.count("admision_recibo:") == 1
    assert cba.leer_admision_recibo(texto) == ("conforme", 0, huella)
    assert huella == cba.calcular_huella_admision(texto)
    assert cba.admision_recibo_conforme(texto)


def test_146s_p01_huella_excluye_la_propia_linea(tmp_path):
    """Editing the ficha body invalidates the persisted receipt."""
    ficha = tmp_path / "FICHA.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    cba.persistir_admision_recibo(ficha, "conforme", 0)
    ficha.write_text(
        ficha.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8"
    )
    assert not cba.admision_recibo_conforme(ficha.read_text(encoding="utf-8"))


def test_146s_p04_dos_reemisiones_una_linea_y_huella_vigente(tmp_path):
    """Re-emission is idempotent and replaces the previous verdict."""
    ficha = tmp_path / "FICHA.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    cba.persistir_admision_recibo(ficha, "no_conforme", 1)
    cba.persistir_admision_recibo(ficha, "conforme", 0)
    texto = ficha.read_text(encoding="utf-8")
    assert texto.count("admision_recibo:") == 1
    assert cba.admision_recibo_conforme(texto)


def test_146s_p01_malformed_or_duplicate_receipt_fails_closed():
    """Malformed and duplicate annotations never pass admission."""
    body = FICHA_CARRIL_CONFORME
    assert not cba.admision_recibo_conforme(body)
    annotated = body + "admision_recibo: veredicto=conforme rc=0 huella=000000000000\n"
    assert not cba.admision_recibo_conforme(annotated + annotated.splitlines(True)[-1])


def test_146s_p01_check_ficha_acepta_clave_nueva():
    """The ficha validators ignore the new admission receipt header key."""
    texto = (
        "admision_recibo: veredicto=conforme rc=0 huella=000000000000\n"
        + FICHA_CARRIL_CONFORME
    )
    assert cba.check_ficha_contract(texto)[0] == 0
    assert cba.check_ficha_carril(texto)[0] == 0


def test_146s_emit_recibo_persiste_en_la_ficha(tmp_path):
    """The receipt emitter persists verdicts and keeps bypasses receipt-free."""
    root = tmp_path / "repo"
    ficha_dir = root / ".agent" / "collaboration"
    archive_dir = ficha_dir / "_archive"
    archive_dir.mkdir(parents=True)
    (ficha_dir / "backlog.md").write_text(
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    (archive_dir / "backlog_done.md").write_text("# Archivo\n", encoding="utf-8")
    # WOT-2026-577a: --emit-recibo deriva el corpus de --corpus-rev (HEAD) del
    # --git-root, asi que el repo temporal necesita un commit real.
    for git_args in (
        ["init", "-b", "main"],
        ["config", "user.email", "builder@example.com"],
        ["config", "user.name", "Builder Test"],
        ["add", "."],
        ["commit", "-m", "base"],
    ):
        subprocess.run(
            ["git", "-C", str(root), *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )

    def emit(candidate_id):
        return subprocess.run(
            [
                sys.executable,
                str(bdc.__file__),
                "--emit-recibo",
                "--git-root",
                str(root),
                "--candidato-id",
                candidate_id,
                "--row-text",
                f"| Media | {candidate_id} | ficha | scope | pending | - | test | - |",
                "--veredicto",
                "NUEVA",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    ficha = ficha_dir / "FICHA_WOT-2026-900a.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    proc = emit("WOT-2026-900a")
    assert proc.returncode == 0
    json.loads(proc.stdout)
    texto = ficha.read_text(encoding="utf-8")
    assert texto.count("admision_recibo:") == 1
    assert re.search(
        r"^admision_recibo: veredicto=conforme rc=0 huella=[0-9a-f]{12}$",
        texto,
        re.MULTILINE,
    )
    assert cba.admision_recibo_conforme(texto)

    # m-04 de WOT-2026-104t: una ficha invalida falla cerrado SIN tocar la ficha.
    # La ausencia de recibo ya es "no admitida" para el consumidor (fail-closed).
    ficha = ficha_dir / "FICHA_WOT-2026-900b.md"
    ficha.write_text("redactada_por: codex\n", encoding="utf-8")
    proc = emit("WOT-2026-900b")
    assert proc.returncode == 1
    assert proc.stdout == ""
    texto_invalido = ficha.read_text(encoding="utf-8")
    assert texto_invalido == "redactada_por: codex\n"
    assert cba.leer_admision_recibo(texto_invalido) is None
    assert not cba.admision_recibo_conforme(texto_invalido)

    ficha = ficha_dir / "FICHA_WOT-2026-900c.md"
    ficha.write_text("redactada_por: codex\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(bdc.__file__),
            "--emit-recibo",
            "--sin-ficha-contrato",
            "--git-root",
            str(root),
            "--candidato-id",
            "WOT-2026-900c",
            "--row-text",
            "| Media | WOT-2026-900c | ficha | scope | pending | - | test | - |",
            "--veredicto",
            "NUEVA",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    json.loads(proc.stdout)
    assert "admision_recibo:" not in ficha.read_text(encoding="utf-8")


def test_check_tr_lenses_requires_two_families_distinct_from_triador():
    ficha = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/glm5.3-flash|APPROVE\n"
    )
    rc, lines = cba.check_tr_lenses(ficha)
    assert rc == 0
    assert lines[0] == "VEREDICTO: LENTES_TR_CONFORME"


def test_check_tr_lenses_mutants_and_boundaries_fail_closed():
    same_family = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/gemma4|APPROVE\n"
    )
    assert cba.check_tr_lenses(same_family)[0] == 1
    assert cba.check_tr_lenses("triador_modelo: kilo|nan/gemma4\n")[0] == 2
    assert (
        cba.check_tr_lenses(
            "triador_modelo: kilo|nan/gemma4\n"
            "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        )[0]
        == 1
    )
    with pytest.raises(cba.MeasurementError):
        cba.parse_ficha_lenses(
            "triador_modelo: kilo|nan/gemma4\nlente_1: kilo|APPROVE\n"
        )
    with pytest.raises(cba.MeasurementError):
        cba.parse_ficha_lenses("lente_1: kilo|nan/gemma4|APPROVE\n")


def test_check_tr_lenses_deduplicates_same_declared_lens():
    same_pair = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: nan_api|deepseek-v4-flash|APPROVE\n"
    )
    assert cba.check_tr_lenses(same_pair)[0] == 1

    padded_index = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_01: nan_api|deepseek-v4-flash|APPROVE\n"
    )
    assert cba.check_tr_lenses(padded_index)[0] == 1

    with pytest.raises(cba.MeasurementError):
        cba.parse_ficha_lenses(
            "triador_modelo: kilo|nan/gemma4\n"
            "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
            "lente_1: kilo|nan/glm5.3-flash|APPROVE\n"
        )
    with pytest.raises(cba.MeasurementError):
        cba.parse_ficha_lenses(
            "triador_modelo: kilo|nan/gemma4\n"
            "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
            "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        )


def test_check_tr_lenses_cli_is_wired(tmp_path, capsys):
    ficha = tmp_path / "FICHA_X.md"
    ficha.write_text(
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/glm5.3-flash|APPROVE\n",
        encoding="utf-8",
    )
    assert cba.main(["--check-tr-lenses", "--ficha", str(ficha)]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "VEREDICTO: LENTES_TR_CONFORME"

    ficha.write_text(
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/gemma4|APPROVE\n",
        encoding="utf-8",
    )
    assert cba.main(["--check-tr-lenses", "--ficha", str(ficha)]) == 1
    assert capsys.readouterr().out.splitlines()[0] == "VEREDICTO: LENTES_TR_NO_CONFORME"

    with pytest.raises(SystemExit) as exc:
        cba.main(["--check-tr-lenses"])
    assert exc.value.code == 2


def test_check_ficha_cli_admits_c14_only_for_tr_and_remaps_missing_verdicts(
    tmp_path, capsys
):
    """ALTA valida c-14 para TR, pero mantiene CO/IM y el CLI de lentes."""
    tr_base = FICHA_CARRIL_CONFORME.replace("redactada_por: co", "redactada_por: tr")
    missing = tmp_path / "missing.md"
    missing.write_text(tr_base + "triador_modelo: kilo|nan/gemma4\n", encoding="utf-8")
    assert cba.main(["--check-ficha", str(missing)]) == 1
    assert "MEDICION_FALLIDA: ficha sin veredictos" in capsys.readouterr().out

    unknown = tmp_path / "unknown.md"
    unknown.write_text(
        tr_base
        + "triador_modelo: inventado_xyz|no-existe\n"
        + "lente_1: inventado_xyz|no-existe-1|APPROVE\n"
        + "lente_2: inventado_xyz|no-existe-2|APPROVE\n",
        encoding="utf-8",
    )
    assert cba.main(["--check-ficha", str(unknown)]) == 2
    capsys.readouterr()

    malformed = tmp_path / "malformed.md"
    malformed.write_text(
        tr_base + "triador_modelo: kilo|nan/gemma4\n" + "lente_1: backend|modelo\n",
        encoding="utf-8",
    )
    assert cba.main(["--check-ficha", str(malformed)]) == 1
    assert "LENTES_TR_NO_CONFORME" in capsys.readouterr().out

    conforming = tmp_path / "conforming.md"
    conforming.write_text(
        tr_base
        + "triador_modelo: kilo|nan/gemma4\n"
        + "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        + "lente_2: kilo|nan/glm5.3-flash|APPROVE\n",
        encoding="utf-8",
    )
    assert cba.main(["--check-ficha", str(conforming)]) == 0
    assert "LENTES_TR_CONFORME" in capsys.readouterr().out

    for author in ("co", "im"):
        path = tmp_path / f"{author}.md"
        path.write_text(
            FICHA_CARRIL_CONFORME.replace(
                "redactada_por: co", f"redactada_por: {author}"
            ),
            encoding="utf-8",
        )
        assert cba.main(["--check-ficha", str(path)]) == 0
        capsys.readouterr()


@pytest.mark.parametrize(
    "autor_modelo",
    (
        "POR_FIJAR_AL_LANZAR_COORDINADORA",
        "POR_FIJAR|gpt-5.6-luna",
        "codex|POR_FIJAR",
        "",
        "codex|gpt-5.6-luna|extra",
        "codex",
        "codex|",
        "|gpt-5.6-luna",
    ),
)
def test_check_ficha_admission_rejects_unfixed_autor_modelo(tmp_path, autor_modelo):
    """ADMISION rechaza cada forma de ``autor_modelo`` no fijado."""
    path = tmp_path / "invalid.md"
    path.write_text(
        FICHA_CARRIL_CONFORME + f"autor_modelo: {autor_modelo}\n",
        encoding="utf-8",
    )

    assert cba.main(["--check-ficha", str(path), "--for-admission"]) == 1


def test_check_ficha_admission_rejects_duplicate_autor_modelo(tmp_path, capsys):
    """ADMISION rechaza dos declaraciones de ``autor_modelo``, ambas fijadas."""
    path = tmp_path / "duplicate.md"
    path.write_text(
        FICHA_CARRIL_CONFORME
        + "autor_modelo: codex|gpt-5.6-luna\n"
        + "autor_modelo: claude|claude-sonnet-5\n",
        encoding="utf-8",
    )

    assert cba.main(["--check-ficha", str(path), "--for-admission"]) == 1
    assert "duplicada" in capsys.readouterr().out


def test_check_ficha_admission_rejects_missing_autor_modelo(tmp_path):
    """ADMISION rechaza una ficha sin declaracion de ``autor_modelo``."""
    path = tmp_path / "missing.md"
    path.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")

    assert cba.main(["--check-ficha", str(path), "--for-admission"]) == 1


@pytest.mark.parametrize(
    "decoy",
    (
        None,
        "autor_modelo_previo: POR_FIJAR\n",
        "revisor_modelo: POR_FIJAR_AL_LANZAR_COORDINADORA\n",
        "lentes: POR_FIJAR\n",
        "Nota: el valor POR_FIJAR aparece aqui en prosa, no como clave.\n",
    ),
)
def test_check_ficha_admission_accepts_fixed_autor_modelo_and_decoys(tmp_path, decoy):
    """ADMISION acepta el autor fijado y no confunde claves o prosa decoy."""
    path = tmp_path / "valid.md"
    text = FICHA_CARRIL_CONFORME + "autor_modelo: codex|gpt-5.6-luna\n"
    if decoy is not None:
        text += decoy
    path.write_text(text, encoding="utf-8")

    assert cba.main(["--check-ficha", str(path), "--for-admission"]) == 0


@pytest.mark.parametrize(
    "autor_modelo_line",
    (
        "- autor_modelo: codex|gpt-5.6-luna\n",
        "* autor_modelo: codex|gpt-5.6-luna\n",
        "AUTOR_MODELO: codex|gpt-5.6-luna\n",
    ),
)
def test_check_ficha_admission_accepts_fixed_autor_modelo_forms(
    tmp_path, autor_modelo_line
):
    """ADMISION acepta las formas validas decoradas y case-insensitive."""
    path = tmp_path / "valid-form.md"
    path.write_text(FICHA_CARRIL_CONFORME + autor_modelo_line, encoding="utf-8")

    assert cba.main(["--check-ficha", str(path), "--for-admission"]) == 0


def test_check_ficha_without_admission_flag_preserves_legacy_rc_and_rejects_with_flag(
    tmp_path,
):
    """Sin ``--for-admission`` las fichas legacy conservan exactamente rc 0."""
    co_text = FICHA_CARRIL_CONFORME.replace(
        "redactada_por: co",
        "redactada_por: co\nautor_modelo: POR_FIJAR_AL_LANZAR_COORDINADORA",
    )
    co_path = tmp_path / "co.md"
    co_path.write_text(co_text, encoding="utf-8")
    assert cba.main(["--check-ficha", str(co_path)]) == 0
    assert cba.main(["--check-ficha", str(co_path), "--for-admission"]) == 1

    tr_base = FICHA_CARRIL_CONFORME.replace("redactada_por: co", "redactada_por: tr")
    tr_text = (
        tr_base.replace(
            "redactada_por: tr",
            "redactada_por: tr\nautor_modelo: POR_FIJAR_AL_LANZAR_COORDINADORA",
        )
        + "triador_modelo: kilo|nan/gemma4\n"
        + "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        + "lente_2: kilo|nan/glm5.3-flash|APPROVE\n"
    )
    tr_path = tmp_path / "tr.md"
    tr_path.write_text(tr_text, encoding="utf-8")
    assert cba.main(["--check-ficha", str(tr_path)]) == 0

    admitted_path = tmp_path / "admitted.md"
    admitted_path.write_text(
        co_text + "admision_recibo: veredicto=conforme rc=0 huella=deadbeef0000\n",
        encoding="utf-8",
    )
    assert cba.main(["--check-ficha", str(admitted_path)]) == 0


@pytest.mark.parametrize(
    "suffix",
    (
        "autor_modelo_previo: POR_FIJAR\n",
        "revisor_modelo: POR_FIJAR\n",
        "lentes: POR_FIJAR\n",
        "evidencia_lente_1: medida con POR_FIJAR en prosa\n",
        "## Seccion\nautor_modelo: POR_FIJAR\n",
    ),
)
def test_check_ficha_admission_ignores_placeholder_decoys_outside_key_window(
    tmp_path, suffix
):
    """Solo una clave de cabecera exacta gobierna la admision de autor_modelo."""
    path = tmp_path / "decoy.md"
    path.write_text(
        FICHA_CARRIL_CONFORME + "autor_modelo: codex|gpt-5.6-luna\n" + suffix,
        encoding="utf-8",
    )

    assert cba.main(["--check-ficha", str(path), "--for-admission"]) == 0


def test_check_ficha_admission_parser_errors_and_composes_carril_failure(
    tmp_path, capsys
):
    """ADMISION exige ficha y conserva el veredicto de carril roto en la composicion."""
    with pytest.raises(SystemExit) as exc:
        cba.main(["--for-admission"])
    assert exc.value.code == 2

    path = tmp_path / "broken.md"
    path.write_text(
        FICHA_CARRIL_CONFORME.replace("carril: E", "carril: BOGUS").replace(
            "redactada_por: co", "redactada_por: co\nautor_modelo: POR_FIJAR"
        ),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        cba.main(
            [
                "--check-ficha",
                str(path),
                "--check-tr-lenses",
                "--for-admission",
            ]
        )
    assert exc.value.code == 2

    assert cba.main(["--check-ficha", str(path), "--for-admission"]) == 1
    output = capsys.readouterr().out
    assert "CARRIL_FICHA_NO_CONFORME" in output
    assert "AUTOR_MODELO_NO_CONFORME" in output


def test_check_autor_modelo_admission_uses_single_source_regex():
    """La funcion usa la constante unica de regex de autor_modelo."""
    assert "_AUTOR_MODELO_LINE_RE" in inspect.getsource(
        cba.check_autor_modelo_admission
    )
    assert inspect.getsource(cba).count("_AUTOR_MODELO_LINE_RE = ") == 1


def test_check_autor_modelo_admission_uses_single_source_sentinel():
    """El centinela del placeholder vive en una sola constante reusada."""
    assert cba.AUTOR_MODELO_PLACEHOLDER_PREFIX == "por_fijar"
    source = inspect.getsource(cba)
    assert source.count("AUTOR_MODELO_PLACEHOLDER_PREFIX = ") == 1
    assert source.count('"por_fijar"') == 1
    assert source.count("def _is_autor_modelo_placeholder") == 1
    assert "_is_autor_modelo_placeholder" in inspect.getsource(
        cba.check_autor_modelo_admission
    )


def test_check_autor_modelo_admission_failure_is_self_service():
    """El rechazo explica la clave, la forma y la validacion aguas abajo."""
    rc, lines = cba.check_autor_modelo_admission(
        "autor_modelo: POR_FIJAR|gpt-5.6-luna\n"
    )

    assert rc == 1
    message = "\n".join(lines)
    assert "autor_modelo" in message
    assert "backend|model" in message
    assert "parse_ficha_models" in message


def test_check_ficha_c14_remap_does_not_change_lens_cli_or_push(tmp_path, monkeypatch):
    """El remapeo solo vive en alta; CLI de lentes y push conservan rc/veredicto."""
    ficha = (
        "redactada_por: tr\n"
        "carril: E\n"
        "triador_modelo: kilo|nan/gemma4\n"
        + "| Clausula | Estado | Evidencia |\n|---|---|---|\n"
        + "".join(f"| L{i} | cumple | medida |\n" for i in range(1, 11))
    )
    path = tmp_path / "tr.md"
    path.write_text(ficha, encoding="utf-8")
    assert cba.main(["--check-tr-lenses", "--ficha", str(path)]) == 2

    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-262b"
    commit_alta_with_ficha(repo, row(ticket), "alta TR sin lentes", ticket, ficha)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, _lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 1
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings)


def test_d03_positive_accepts_declared_admission_families():
    ficha = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: claude|sonnet-5|APPROVE\n"
        "lente_2: opencode|nan/mimo-v2.6-flash|APPROVE\n"
    )
    rc, lines = cba.check_tr_lenses(ficha)
    assert rc == 0
    assert any("familia del triador: gemma" in line for line in lines)


def test_d03_mutant_rejects_second_triador_family():
    ficha = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: claude|sonnet-5|APPROVE\n"
        "lente_2: kilo|nan/gemma4|APPROVE\n"
    )
    rc, lines = cba.check_tr_lenses(ficha)
    assert rc == 1
    assert any("comparte familia" in line.casefold() for line in lines)


def _write_ficha(repo: Path, ticket: str, text: str) -> None:
    path = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    path.write_text(text, encoding="utf-8")


@contextmanager
def _temporary_ticket_worktree(repo: Path, parent: Path, branch: str):
    """Create and remove one real temporary triaje/implantador worktree."""
    worktree = parent / branch.replace("/", "-")
    git(repo, "worktree", "add", "-b", branch, str(worktree), "main")
    try:
        yield worktree
    finally:
        git(repo, "worktree", "remove", "--force", str(worktree))


def _approved_history_ficha() -> str:
    return (
        FICHA_CARRIL_CONFORME
        + "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        + "lente_2: kilo|nan/glm5.3-flash|APPROVE\n"
    )


def test_f01_check_ficha_rejects_same_id_in_real_sibling_worktree(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """f-01: an exact duplicate in a real sibling names its collision path."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = init_repo(tmp_path / "motor")
    ticket = "WOT-2026-266c"
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")

    with _temporary_ticket_worktree(repo, tmp_path, "triaje/f01") as sibling:
        sibling_ficha = sibling / ".agent" / "collaboration" / ficha.name
        sibling_ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])

    output = capsys.readouterr().out
    assert rc == 1
    assert "VEREDICTO: FICHA_ID_COLISION" in output
    assert str(sibling_ficha) in output


def test_f02_check_ficha_uses_exact_id_suffix_boundary(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """f-02: 266, 266a and 266c coexist without prefix collisions."""
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo = init_repo(tmp_path / "motor")
    ticket = "WOT-2026-266c"
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")

    with _temporary_ticket_worktree(repo, tmp_path, "implantador/f02") as sibling:
        for other_ticket in ("WOT-2026-266", "WOT-2026-266a"):
            _write_ficha(sibling, other_ticket, FICHA_CARRIL_CONFORME)
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])

    output = capsys.readouterr().out
    assert rc == 0
    assert "VEREDICTO: FICHA_ID_COLISION" not in output


def test_f03_check_ficha_excludes_only_fully_admitted_historical_copy(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """f-03: APPROVE/APPROVE + no reservation + D admission is excludable."""
    repo = init_repo(tmp_path / "motor")
    ticket = "WOT-2026-266c"
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    destination = init_repo(tmp_path / "destination", backlog_extra=row(ticket))
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destination))

    with _temporary_ticket_worktree(repo, tmp_path, "triaje/f03") as sibling:
        _write_ficha(sibling, ticket, _approved_history_ficha())
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])

    output = capsys.readouterr().out
    assert rc == 0
    assert "VEREDICTO: FICHA_ID_COLISION" not in output


def test_f03_additional_provisional_copy_without_d_admission_fails_closed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Two APPROVE lenses do not exclude an id that D has not admitted."""
    repo = init_repo(tmp_path / "motor")
    ticket = "WOT-2026-266c"
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    destination = init_repo(tmp_path / "destination")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destination))

    with _temporary_ticket_worktree(
        repo, tmp_path, "triaje/f03-provisional"
    ) as sibling:
        sibling_ficha = sibling / ".agent" / "collaboration" / ficha.name
        sibling_ficha.write_text(_approved_history_ficha(), encoding="utf-8")
        rc = cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)])

    output = capsys.readouterr().out
    assert rc == 1
    assert str(sibling_ficha) in output


def test_f04_check_ficha_cli_is_wired_to_collision_scan(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """f-04: the collision is enforced through the real --check-ficha CLI."""
    repo = init_repo(tmp_path / "motor")
    destination = init_repo(tmp_path / "destination")
    ticket = "WOT-2026-266c"
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    destination_ficha = destination / ".agent" / "collaboration" / ficha.name
    destination_ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destination))

    assert cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)]) == 1
    output = capsys.readouterr().out
    assert "VEREDICTO: FICHA_ID_COLISION" in output
    assert str(destination_ficha) in output

    destination_ficha.unlink()
    assert cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)]) == 0
    assert "VEREDICTO: FICHA_ID_COLISION" not in capsys.readouterr().out


def test_f05_measurement_warning_does_not_hide_seen_collision(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """f-05: an unreadable worktree scan warns; a D collision still fails."""
    candidate_root = tmp_path / "candidate"
    candidate_root.mkdir()
    ficha = candidate_root / "FICHA_WOT-2026-266c.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")

    assert (
        cba.main(["--git-root", str(candidate_root), "--check-ficha", str(ficha)]) == 0
    )
    warning = capsys.readouterr().out
    assert "AVISO: FICHA_ID_SCAN_NO_MEDIBLE" in warning

    destination = tmp_path / "destination"
    (destination / ".agent" / "collaboration").mkdir(parents=True)
    destination_ficha = destination / ".agent" / "collaboration" / ficha.name
    destination_ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destination))

    assert (
        cba.main(["--git-root", str(candidate_root), "--check-ficha", str(ficha)]) == 1
    )
    output = capsys.readouterr().out
    assert "AVISO: FICHA_ID_SCAN_NO_MEDIBLE" in output
    assert "VEREDICTO: FICHA_ID_COLISION" in output
    assert str(destination_ficha) in output


def test_check_ficha_git_worktree_timeout_is_bounded_and_fail_closed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """o-01/o-02: a blocked worktree listing becomes MEDICION_FALLIDA."""
    ficha = tmp_path / "FICHA_WOT-2026-232o.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8")
    original_run = cba.subprocess.run

    def blocked_worktree_list(args, **kwargs):
        if args[:4] == ["git", "-C", str(tmp_path), "worktree"]:
            assert kwargs["timeout"] == cba.GIT_COMMAND_TIMEOUT_SECONDS
            time.sleep(0.01)
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
        return original_run(args, **kwargs)

    monkeypatch.setattr(cba.subprocess, "run", blocked_worktree_list)
    started = time.monotonic()
    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])
    elapsed = time.monotonic() - started

    assert rc == 2
    assert elapsed < 1
    output = capsys.readouterr().out
    assert "MEDICION_FALLIDA" in output
    assert "timeout" in output.casefold()


def _primary_trigger_ficha(receipt: str = "") -> str:
    return (
        "redactada_por: co\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/glm5.3-flash|APPROVE\n"
        "## Files Likely Touched\n"
        "- AGENTS.md\n"
        f"{receipt}"
    )


def _flt_script_ficha(*paths: str) -> str:
    """Build a conforming ficha with the requested FLT bullets."""
    return (
        FICHA_CARRIL_CONFORME
        + "## Files Likely Touched\n"
        + "".join(f"- {path}\n" for path in paths)
    )


def test_check_ficha_warns_flt_new_script_without_counter(
    tmp_path: Path, capsys
) -> None:
    """An absent scripts/*.py FLT path emits a non-blocking warning."""
    ficha = tmp_path / "ficha.md"
    ficha.write_text(_flt_script_ficha("scripts/zz_tmp_nuevo.py"), encoding="utf-8")

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    assert (
        "AVISO: flt_scripts_sin_contador: scripts/zz_tmp_nuevo.py declarado en FLT "
        "sin tests/unit/test_152b2_link_readers_bom.py"
    ) in capsys.readouterr().out


def test_check_ficha_no_warning_when_counter_present(tmp_path: Path, capsys) -> None:
    """The exact counter bullet suppresses the warning for absent scripts."""
    ficha = tmp_path / "ficha.md"
    ficha.write_text(
        _flt_script_ficha(
            "scripts/zz_tmp_nuevo.py", "tests/unit/test_152b2_link_readers_bom.py"
        ),
        encoding="utf-8",
    )

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    assert "flt_scripts_sin_contador" not in capsys.readouterr().out


def test_check_ficha_no_warning_for_existing_scripts(tmp_path: Path, capsys) -> None:
    """An existing scripts/*.py FLT path is not a new-script candidate."""
    script = tmp_path / "scripts" / "check_loop_execution.py"
    script.parent.mkdir()
    script.write_text("# existing\n", encoding="utf-8")
    ficha = tmp_path / "ficha.md"
    ficha.write_text(
        _flt_script_ficha("scripts/check_loop_execution.py"), encoding="utf-8"
    )

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    assert "flt_scripts_sin_contador" not in capsys.readouterr().out


def test_check_ficha_disk_check_uses_real_tree(tmp_path: Path, capsys) -> None:
    """The warning changes when the candidate is created in the checked root."""
    ficha = tmp_path / "ficha.md"
    ficha.write_text(_flt_script_ficha("scripts/zz_tmp_nuevo.py"), encoding="utf-8")
    args = ["--git-root", str(tmp_path), "--check-ficha", str(ficha)]

    assert cba.main(args) == 0
    assert "flt_scripts_sin_contador" in capsys.readouterr().out

    candidate = tmp_path / "scripts" / "zz_tmp_nuevo.py"
    candidate.parent.mkdir()
    candidate.write_text("# now exists\n", encoding="utf-8")

    assert cba.main(args) == 0
    assert "flt_scripts_sin_contador" not in capsys.readouterr().out


def test_532_nested_script_does_not_warn(tmp_path: Path, capsys) -> None:
    """Nested scripts are ignored while first-level scripts are checked."""
    ficha = tmp_path / "ficha.md"
    ficha.write_text(
        _flt_script_ficha("scripts/flight/zz_532_nuevo.py"), encoding="utf-8"
    )

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("AVISO: flt_scripts_sin_contador:") == 0

    ficha.write_text(_flt_script_ficha("scripts/zz_532_nuevo.py"), encoding="utf-8")

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("AVISO: flt_scripts_sin_contador:") == 1


def test_532_script_existing_only_in_motor_does_not_warn(
    tmp_path: Path, capsys
) -> None:
    """A script present in the motor is not a new destination script."""
    ficha = tmp_path / "ficha.md"
    ficha.write_text(
        _flt_script_ficha("scripts/check_backlog_admission.py"), encoding="utf-8"
    )

    assert (tmp_path / "scripts" / "check_backlog_admission.py").exists() is False

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("AVISO: flt_scripts_sin_contador:") == 0


def test_532_script_existing_only_in_root_does_not_warn(tmp_path: Path, capsys) -> None:
    """A script present only in root is not a new script candidate."""
    script = tmp_path / "scripts" / "zz_532_solo_root.py"
    script.parent.mkdir()
    script.write_text("# existing\n", encoding="utf-8")
    ficha = tmp_path / "ficha.md"
    ficha.write_text(_flt_script_ficha("scripts/zz_532_solo_root.py"), encoding="utf-8")

    assert (cba._MOTOR_ROOT / "scripts" / "zz_532_solo_root.py").exists() is False

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("AVISO: flt_scripts_sin_contador:") == 0


def test_532_script_absent_in_both_roots_warns_once(tmp_path: Path, capsys) -> None:
    """Only scripts absent from both roots emit the warning."""
    ficha = tmp_path / "ficha.md"
    ficha.write_text(
        _flt_script_ficha(
            "scripts/check_backlog_admission.py", "scripts/zz_532_ausente.py"
        ),
        encoding="utf-8",
    )

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("AVISO: flt_scripts_sin_contador:") == 1
    assert [
        line
        for line in out.splitlines()
        if line.startswith("AVISO: flt_scripts_sin_contador:")
    ] == [
        (
            "AVISO: flt_scripts_sin_contador: scripts/zz_532_ausente.py declarado "
            "en FLT sin tests/unit/test_152b2_link_readers_bom.py"
        )
    ]

    ficha.write_text(
        _flt_script_ficha(
            "scripts/check_backlog_admission.py",
            "scripts/zz_532_ausente.py",
            "tests/unit/test_152b2_link_readers_bom.py",
        ),
        encoding="utf-8",
    )

    rc = cba.main(["--git-root", str(tmp_path), "--check-ficha", str(ficha)])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("AVISO: flt_scripts_sin_contador:") == 0


def test_wot_2026_231f_explicit_range_applies_primary_source(
    monkeypatch, tmp_path, capsys
):
    """El rango explícito también ejecuta PRIMARY_SOURCE_CHECK."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231f"
    candidate = row(ticket)
    commit = commit_alta_with_ficha(
        repo, candidate, "alta sin recibo", ticket, _primary_trigger_ficha()
    )

    code = cba.main(
        [
            "--git-root",
            str(repo),
            "--base",
            cutoff,
            "--head",
            commit,
            "--json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert any(
        finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
        for finding in report["findings"]
    )


def test_wot_2026_231f_partial_base_is_used(tmp_path, capsys):
    """--base sin --head conserva la base solicitada y resuelve HEAD."""
    repo = init_repo(tmp_path)
    first = "WOT-2026-231f"
    first_sha = commit_alta(repo, row(first), "primera alta")
    second = "WOT-2026-231g"
    second_sha = commit_alta(repo, row(second), "segunda alta")

    assert cba.main(["--git-root", str(repo), "--base", first_sha]) == 1
    output = capsys.readouterr().out
    assert f"rango auditado: {first_sha[:12]}..{second_sha[:12]}" in output
    assert first not in output
    assert second in output


def test_wot_2026_231f_partial_head_uses_merge_base_and_stops_at_head(
    monkeypatch, tmp_path, capsys
):
    """--head sin --base usa merge-base y no audita commits posteriores a Y."""
    repo = init_repo(tmp_path)
    base = git(repo, "rev-parse", "refs/remotes/origin/main").strip()
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", base)
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", base)

    before = "WOT-2026-231h"
    y = commit_alta_with_ficha(
        repo,
        row(before),
        "alta antes de Y",
        before,
        _primary_trigger_ficha(),
    )
    after = "WOT-2026-231i"
    commit_alta(repo, row(after), "alta posterior a Y")

    assert cba.main(["--git-root", str(repo), "--head", y, "--json"]) == 1
    output = capsys.readouterr().out
    report = json.loads(output)
    assert f"rango auditado: {base[:12]}..{y[:12]}" in output
    assert before in output
    assert after not in output
    assert cba.VER_PRIMARY_SOURCE_NO_CONFORME in output
    assert any(
        finding["veredicto"] == cba.LENTES_TR_CONFORME for finding in report["findings"]
    )


def test_default_range_is_single_source_for_closeout_and_partial_cli(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    """El rango implicito se resuelve en una unica fuente mutable.

    Before: el repositorio sintetico tiene una alta post-base y el contrato
        documentado se calcula de forma independiente con git.
    During: se comprueba el rango productivo por closeout y por CLI parcial,
        y despues se muta el unico resolver a ``HEAD..HEAD``.
    After: ambos caminos dejan de auditar la alta cuando cambia esa fuente.
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-161c"), "alta sin recibo")
    expected_base = git(repo, "merge-base", "origin/main", "HEAD").strip()
    expected_head = git(repo, "rev-parse", "HEAD").strip()
    expected = (expected_base, expected_head)

    assert cba.resolve_default_range(repo) == expected

    close_code, close_lines, skipped, _findings = cba._audit_closeout(
        repo, cutoff_sha=""
    )
    close_output = "\n".join(close_lines)
    assert not skipped
    assert close_code == 1, close_output
    assert f"rango auditado: {expected_base[:12]}..{expected_head[:12]}" in close_output

    cli_code = cba.main(["--git-root", str(repo), "--head", expected_head])
    cli_output = capsys.readouterr().out
    assert cli_code == 1
    assert f"rango auditado: {expected_base[:12]}..{expected_head[:12]}" in cli_output

    monkeypatch.setattr(
        cba, "resolve_default_range", lambda _repo: (expected_head, expected_head)
    )

    mutated_close_code, mutated_close_lines, skipped, _findings = cba._audit_closeout(
        repo, cutoff_sha=""
    )
    mutated_close_output = "\n".join(mutated_close_lines)
    assert not skipped
    assert mutated_close_code == 0, mutated_close_output
    assert f"0 commits en el rango {expected_head[:12]}..{expected_head[:12]}" in (
        mutated_close_output
    )

    mutated_cli_code = cba.main(["--git-root", str(repo), "--head", expected_head])
    mutated_cli_output = capsys.readouterr().out
    assert mutated_cli_code == 0
    assert (
        f"rango auditado: {expected_head[:12]}..{expected_head[:12]} (0 commit(s))"
        in (mutated_cli_output)
    )


def test_wot_2026_231f_explicit_range_applies_c14_to_tr_ficha(
    monkeypatch, tmp_path, capsys
):
    """Un rango explícito aplica c-14 real a una ficha redactada por TR."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231j"
    ficha = (
        "redactada_por: tr\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: kilo|nan/gemma4|APPROVE\n"
        "lente_2: claude|sonnet-5|APPROVE\n"
        "## Files Likely Touched\n"
        "- AGENTS.md\n"
    )
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta TR con c-14 inválido", ticket, ficha
    )

    code = cba.main(
        [
            "--git-root",
            str(repo),
            "--base",
            cutoff,
            "--head",
            commit,
            "--json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert any(
        finding["veredicto"] == cba.LENTES_TR_NO_CONFORME
        for finding in report["findings"]
    )


def test_wot_2026_231f_unresolvable_partial_range_is_measurement_failure(
    tmp_path, capsys
):
    """Un rango parcial sin origin produce el error de medición existente."""
    repo = tmp_path / "repo"
    (repo / BACKLOG_REL).parent.mkdir(parents=True)
    git(tmp_path, "init", str(repo))
    git(repo, "config", "user.email", "builder@example.com")
    git(repo, "config", "user.name", "Builder Test")
    (repo / BACKLOG_REL).write_text(HEADER, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    head = git(repo, "rev-parse", "HEAD").strip()

    assert cba.main(["--git-root", str(repo), "--head", head]) == 2
    assert "MEDICION_FALLIDA" in capsys.readouterr().out


def test_wot_2026_231f_retroactive_primary_warning_is_non_blocking(
    monkeypatch, tmp_path
):
    """La exención degrada solo PRIMARY_SOURCE defectuoso y no bloquea."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231e"
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta retroactiva", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, commit)
    alta = {"id": ticket, "commit": commit}
    lines: list[str] = []
    finding = cba._primary_source_finding(repo, alta, lines)
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    assert "DEC ee81f56e" in lines[-1]
    code, final_lines, findings = cba._apply_lens_and_primary_checks(
        repo, commit, [alta], ["VEREDICTO GLOBAL: RECIBO_COHERENTE"], [], 0
    )
    assert code == 0
    assert "VEREDICTO GLOBAL: FALLO" not in "\n".join(final_lines)
    assert findings == [finding]


@pytest.mark.parametrize(
    "ticket",
    [
        "WOT-2026-146s",
        "WOT-2026-226e",
        "WOT-2026-266d",
        "WOT-2026-281a",
        "WOT-2026-283a",
    ],
)
def test_dec_e0f1a909_exempts_five_altas_with_their_own_label(
    monkeypatch, tmp_path, ticket
):
    """Las 5 altas de DEC e0f1a909 degradan a WARN con su DEC; un id ajeno sigue FALLO."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta retroactiva", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, commit)
    lines: list[str] = []
    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, lines)
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    assert "DEC e0f1a909" in lines[-1]
    assert "DEC ee81f56e" not in lines[-1]

    other = "WOT-2026-999z"
    commit2 = commit_alta_with_ficha(
        repo, row(other), "alta no exenta", other, _primary_trigger_ficha()
    )
    lines2: list[str] = []
    finding2 = cba._primary_source_finding(
        repo, {"id": other, "commit": commit2}, lines2
    )
    assert finding2 is not None
    assert finding2["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME


@pytest.mark.parametrize("ticket", ["WOT-2026-088p", "WOT-2026-141b"])
def test_dec_5be64f90_exempts_two_altas_with_their_own_label(
    monkeypatch, tmp_path, ticket
):
    """Las dos altas de DEC 231r degradan PRIMARY_SOURCE con su DEC."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta retroactiva", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, commit)
    lines: list[str] = []

    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, lines)

    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    assert "DEC 5be64f90 (WOT-2026-231r)" in lines[-1]
    assert "DEC ee81f56e" not in lines[-1]


_WOT_2026_397A_PRIMARY_CASES = (
    ("WOT-2026-369b", "585234b6ff33", cba.VER_PRIMARY_SOURCE_NO_CONFORME),
    ("WOT-2026-146x", "7880ea8fe4c2", cba.VER_PRIMARY_SOURCE_NO_CONFORME),
    ("WOT-2026-387j", "15dac8f4f284", cba.VER_PRIMARY_SOURCE_NO_CONFORME),
    ("WOT-2026-232j", "f17805345a79", cba.VER_PRIMARY_SOURCE_NO_CONFORME),
    ("WOT-2026-390a", "fb944d9090ba", cba.VER_PRIMARY_SOURCE_NO_CONFORME),
)

_WOT_2026_397A_FICHA_HISTORICAL_SHAS = {
    "WOT-2026-369b": "585234b6ff33",
    "WOT-2026-146x": "7880ea8fe4c2",
    "WOT-2026-387j": "15dac8f4f284",
    "WOT-2026-232j": "f17805345a79",
    "WOT-2026-390a": "fb944d9090ba",
}


@pytest.mark.parametrize(
    "ticket, historical_sha12, expected_verdict", _WOT_2026_397A_PRIMARY_CASES
)
def test_dec_9556aa2d_exempts_five_altas_with_their_own_label(
    monkeypatch, tmp_path, ticket, historical_sha12, expected_verdict
):
    """Las cinco altas nominales conservan su tabla id/commit/veredicto y DEC."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta retroactiva", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, commit)
    lines: list[str] = []
    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, lines)
    assert finding is not None
    assert _WOT_2026_397A_FICHA_HISTORICAL_SHAS[ticket] == historical_sha12
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    assert "DEC 9556aa2d (WOT-2026-397a)" in lines[-1]
    assert "WOT-2026-397a" in lines[-1]
    assert "DEC ee81f56e" not in lines[-1]


def test_dec_9556aa2d_closed_sets_reject_synthetic_sixth_id():
    """Un sexto id no entra en ninguna de las dos listas nominales."""
    assert (
        frozenset(
            {
                "WOT-2026-369b",
                "WOT-2026-146x",
                "WOT-2026-387j",
                "WOT-2026-232j",
                "WOT-2026-390a",
            }
        )
        == cba.PRIMARY_SOURCE_EXEMPT_DEC_9556AA2D
    )
    synthetic = "WOT-2026-999z"
    assert synthetic not in cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT
    assert synthetic not in cba.PRIMARY_SOURCE_EXEMPT_DEC_9556AA2D


def test_dec_9556aa2d_global_positive_and_sixth_negative(monkeypatch, tmp_path):
    """Las cinco pasan globalmente; un sexto defecto conserva el fallo."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", "unresolvable-lenses-cutoff")
    altas: list[dict] = []
    for ticket, _historical_sha12, _expected_verdict in _WOT_2026_397A_PRIMARY_CASES:
        commit = commit_alta_with_ficha(
            repo, row(ticket), "alta retroactiva", ticket, _primary_trigger_ficha()
        )
        _allow_synthetic_primary_source_commit(monkeypatch, ticket, commit)
        altas.append({"id": ticket, "commit": commit})

    code, lines, findings = cba._apply_lens_and_primary_checks(
        repo, altas[-1]["commit"], altas, ["VEREDICTO GLOBAL: RECIBO_COHERENTE"], [], 0
    )
    assert code == 0
    assert "VEREDICTO GLOBAL: FALLO" not in "\n".join(lines)
    assert {finding["candidato_id"] for finding in findings} == {
        ticket for ticket, _sha12, _verdict in _WOT_2026_397A_PRIMARY_CASES
    }
    assert all(
        finding["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
        for finding in findings
    )
    assert all("9556aa2d" in finding["motivos"][0] for finding in findings)
    assert all("WOT-2026-397a" in finding["motivos"][0] for finding in findings)

    synthetic = "WOT-2026-999z"
    synthetic_commit = commit_alta_with_ficha(
        repo, row(synthetic), "alta no exenta", synthetic, _primary_trigger_ficha()
    )
    code2, lines2, findings2 = cba._apply_lens_and_primary_checks(
        repo,
        synthetic_commit,
        [{"id": synthetic, "commit": synthetic_commit}],
        ["VEREDICTO GLOBAL: RECIBO_COHERENTE"],
        [],
        0,
    )
    assert code2 == 1
    assert any(
        finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
        for finding in findings2
    )
    assert "VEREDICTO GLOBAL: FALLO" in "\n".join(lines2)


def test_dec_9556aa2d_decision_and_withdrawal_are_traceable():
    """El codigo conserva el messageId y la condicion de retirada nominal."""
    source = (
        Path(__file__).resolve().parents[2] / "scripts" / "check_backlog_admission.py"
    ).read_text(encoding="utf-8")
    assert "9556aa2d-9b76-4f53-85fc-4110e633daf5" in source
    assert "Se retira cuando las 5 queden regularizadas con" in source
    assert "fichas y recibos historicos conformes" in source


def test_wot_2026_231f_exemption_does_not_skip_c14(monkeypatch, tmp_path):
    """La exención de PRIMARY_SOURCE no altera el control c-14."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231e"
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta c14 defectuosa", ticket, "redactada_por: codex\n"
    )
    lines: list[str] = []
    finding = cba._c14_finding(repo, {"id": ticket, "commit": commit}, cutoff, lines)
    assert finding["veredicto"] == cba.LENTES_TR_NO_CONFORME
    code, _lines, findings = cba._apply_lens_and_primary_checks(
        repo, commit, [{"id": ticket, "commit": commit}], [], [], 0
    )
    assert any(item["veredicto"] == cba.LENTES_TR_NO_CONFORME for item in findings)
    assert code == 1


def test_wot_2026_231f_exempt_conforming_primary_stays_conforme(monkeypatch, tmp_path):
    """Una exención conforme no fabrica un WARN retroactivo."""
    expected = frozenset(
        {
            "WOT-2026-231e",
            "WOT-2026-237b",
            "WOT-2026-146b",
            "WOT-2026-174b",
            "WOT-2026-215c",
            "WOT-2026-088p",
            "WOT-2026-141b",
            "WOT-2026-146s",
            "WOT-2026-226e",
            "WOT-2026-266d",
            "WOT-2026-281a",
            "WOT-2026-283a",
            "WOT-2026-369b",
            "WOT-2026-146x",
            "WOT-2026-387j",
            "WOT-2026-232j",
            "WOT-2026-390a",
            "WOT-2026-232q",
            "WOT-2026-402a",
            "WOT-2026-568",
            "WOT-2026-568b",
            "WOT-2026-569",
            "WOT-2026-104w",
        }
    )
    assert isinstance(cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT, frozenset)
    assert expected == cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT

    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231e"
    commit = commit_alta_with_ficha(
        repo,
        row(ticket),
        "alta retroactiva con recibo PRIMARY_SOURCE",
        ticket,
        normative_flt_ficha(primary_source_receipt(ticket)),
    )
    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_CONFORME
    assert finding["veredicto"] != cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE


def test_primary_source_retroactive_commit_table_is_closed_and_complete():
    """La tabla tiene exactamente los 23 IDs y los SHA12 documentados."""
    expected = {
        "WOT-2026-231e": "2ef767a50dcb",
        "WOT-2026-237b": "11416c96d4f7",
        "WOT-2026-146b": "0ddd1296b81e",
        "WOT-2026-174b": "79bdfe0cff35",
        "WOT-2026-215c": "ff8b4205ba19",
        "WOT-2026-088p": "351ddb6df4e3",
        "WOT-2026-141b": "b54bf8cb23db",
        "WOT-2026-146s": "1ddc49e4f852",
        "WOT-2026-226e": "b2d2df77b93a",
        "WOT-2026-266d": "5bb00e7a6ee1",
        "WOT-2026-281a": "9bb547f615da",
        "WOT-2026-283a": "f5a0b4a3b865",
        "WOT-2026-369b": "585234b6ff33",
        "WOT-2026-146x": "7880ea8fe4c2",
        "WOT-2026-387j": "15dac8f4f284",
        "WOT-2026-232j": "f17805345a79",
        "WOT-2026-390a": "fb944d9090ba",
        "WOT-2026-232q": "bc575aa54a9a",
        "WOT-2026-402a": "c0144d8dbdf0",
        "WOT-2026-568": "7f5cf7017fbb",
        "WOT-2026-568b": "31da3555cf70",
        "WOT-2026-569": "3e0049890ced",
        "WOT-2026-104w": "380d42e044f0",
    }

    assert set(expected) == cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT
    assert {
        ticket: frozenset({sha12}) for ticket, sha12 in expected.items()
    } == cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS


def test_primary_source_same_id_different_commit_does_not_degrade(
    monkeypatch, tmp_path
):
    """El mismo ID con otro commit falla PRIMARY_SOURCE_CHECK y rc global 1."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-232q"
    first_commit = commit_alta_with_ficha(
        repo, row(ticket), "alta historica sintetica", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, first_commit)

    exact_lines: list[str] = []
    exact = cba._primary_source_finding(
        repo, {"id": ticket, "commit": first_commit}, exact_lines
    )
    assert exact is not None
    assert exact["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE

    different_commit = commit_alta_with_ficha(
        repo, row(ticket), "realta del mismo id", ticket, _primary_trigger_ficha()
    )
    different_lines: list[str] = []
    different = cba._primary_source_finding(
        repo, {"id": ticket, "commit": different_commit}, different_lines
    )
    assert different is not None
    assert different["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
    assert cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE not in different_lines[-1]

    code, lines, findings = cba._apply_lens_and_primary_checks(
        repo,
        different_commit,
        [{"id": ticket, "commit": different_commit}],
        ["VEREDICTO GLOBAL: RECIBO_COHERENTE"],
        [],
        0,
    )
    assert code == 1
    assert any(
        finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
        for finding in findings
    )
    assert "VEREDICTO GLOBAL: FALLO" in "\n".join(lines)


def test_primary_source_exempt_id_without_table_commit_fails_closed(
    monkeypatch, tmp_path
):
    """Un ID aún exento pero ausente de la tabla no puede degradarse."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-402a"
    commits = dict(cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS)
    commits.pop(ticket)
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS", commits)
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta sin entrada de tabla", ticket, _primary_trigger_ficha()
    )

    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME


_WOT_2026_397B_PRIMARY_CASES = (
    ("WOT-2026-232q", "bc575aa54a9a"),
    ("WOT-2026-402a", "c0144d8dbdf0"),
)

_WOT_2026_397B_FICHA_HISTORICAL_SHAS = {
    "WOT-2026-232q": "bc575aa54a9a",
    "WOT-2026-402a": "c0144d8dbdf0",
}


@pytest.mark.parametrize("ticket, historical_sha12", _WOT_2026_397B_PRIMARY_CASES)
def test_dec_e3d47c4b_exempts_two_altas_with_their_own_label(
    monkeypatch, tmp_path, ticket, historical_sha12
):
    """Las dos altas nominales conservan su lista cerrada y etiqueta DEC."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta retroactiva", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, commit)
    lines: list[str] = []
    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, lines)
    assert finding is not None
    assert _WOT_2026_397B_FICHA_HISTORICAL_SHAS[ticket] == historical_sha12
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    assert "DEC e3d47c4b (WOT-2026-397b)" in lines[-1]
    assert "DEC ee81f56e" not in lines[-1]


def test_dec_e3d47c4b_is_a_closed_primary_source_subset():
    """La nueva DEC solo ampara los dos IDs nombrados."""
    assert frozenset({"WOT-2026-232q", "WOT-2026-402a"}) == (
        cba.PRIMARY_SOURCE_EXEMPT_DEC_E3D47C4B
    )
    assert (
        cba.PRIMARY_SOURCE_EXEMPT_DEC_E3D47C4B <= cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT
    )
    assert "WOT-2026-999z" not in cba.PRIMARY_SOURCE_EXEMPT_DEC_E3D47C4B


def test_standalone_rejects_verdict_outside_set():
    ficha = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|RECHAZO\n"
        "lente_2: kilo|nan/glm5.3-flash|APPROVE\n"
    )
    rc, lines = cba.check_tr_lenses(ficha)
    assert rc == 1
    assert lines[0] == "VEREDICTO: LENTES_TR_NO_CONFORME"
    assert "solo APPROVE cuenta" in "\n".join(lines)


def test_standalone_rejects_same_family_pair():
    ficha = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/deepseek-v4-flash|APPROVE\n"
    )
    rc, lines = cba.check_tr_lenses(ficha)
    assert rc == 1
    assert "comparten familia" in "\n".join(lines)


def _family_ficha(family: str, origin: str) -> str:
    return FICHA_CARRIL_CONFORME + f"- Familia: {family}\n" + f"- Origen: {origin}\n"


def test_family_numbering_cli_rejects_divergent_nnn_and_names_both_fichas(
    tmp_path, capsys, monkeypatch
):
    ficha_900 = tmp_path / "FICHA_WOT-2026-900.md"
    ficha_901 = tmp_path / "FICHA_WOT-2026-901.md"
    ficha_900.write_text(_family_ficha("Admission", "Vuelo 1"), encoding="utf-8")
    ficha_901.write_text(_family_ficha("admission", "  vuelo   1 "), encoding="utf-8")

    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo_aislado = init_repo(tmp_path / "repo_aislado")
    assert (
        cba.main(["--git-root", str(repo_aislado), "--check-ficha", str(ficha_900)])
        == 1
    )
    output = capsys.readouterr().out
    assert "FICHA_WOT-2026-900.md" in output
    assert "FICHA_WOT-2026-901.md" in output
    assert "900" in output
    assert "901" in output
    assert "admission" in output
    assert "vuelo 1" in output


def test_family_numbering_accepts_letter_suffixes_and_ignores_nonmatching_groups(
    tmp_path,
):
    for name, text in {
        "FICHA_WOT-2026-900.md": _family_ficha("Admission", "Vuelo 1"),
        "FICHA_WOT-2026-900a.md": _family_ficha("admission", "vuelo 1"),
        "FICHA_WOT-2026-900b.md": _family_ficha("ADMISSION", " VUELO  1 "),
        "FICHA_WOT-2026-267.md": _family_ficha("", "vuelo 2"),
        "FICHA_WOT-2026-268.md": _family_ficha("", "vuelo 2"),
        "FICHA_WOT-2026-269.md": _family_ficha("other", "vuelo 2"),
    }.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    fichas = {
        path.name: path.read_text(encoding="utf-8")
        for path in tmp_path.glob("FICHA_*.md")
    }
    assert cba.check_family_numbering(fichas) == (0, [])


def test_family_numbering_is_wired_into_cli_and_closeout(monkeypatch, tmp_path):
    calls = []

    def spy(fichas):
        calls.append(tuple(sorted(fichas)))
        return 0, []

    monkeypatch.setattr(cba, "check_family_numbering", spy)
    ficha = tmp_path / "FICHA_WOT-2026-900.md"
    ficha.write_text(_family_ficha("Admission", "Vuelo 1"), encoding="utf-8")
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    repo_aislado = init_repo(tmp_path / "repo_aislado")
    assert cba.main(["--git-root", str(repo_aislado), "--check-ficha", str(ficha)]) == 0

    monkeypatch.setattr(cba, "_is_ancestor", lambda *args: False)
    monkeypatch.setattr(
        cba,
        "_dir_children_at_rev",
        lambda *args: [
            (".agent/collaboration/FICHA_WOT-2026-900.md", ficha.read_bytes())
        ],
    )
    cba._apply_lens_and_primary_checks(
        tmp_path, "head", [{"id": "WOT-2026-900", "commit": "commit"}], [], [], 0
    )
    assert len(calls) == 2
    assert all("FICHA_WOT-2026-900.md" in call for call in calls)


GUARD = Path(__file__).resolve().parents[2] / "scripts" / "check_backlog_admission.py"

BACKLOG_REL = ".agent/collaboration/backlog.md"
ARCHIVE_REL = ".agent/collaboration/_archive/backlog_done.md"
MEMORIA_REL = "mem/obs.jsonl"

HEADER = (
    "# Backlog (cola viva)\n\n## Vista rapida\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|---|---|---|---|---|---|---|---|\n"
)


def row(ticket: str, titulo: str = "ficha de prueba") -> str:
    return f"| Media | {ticket} | {titulo} deliverable_type: code | s | pending | - | test | - |\n"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout


def _build_repo(tmp_path: Path, backlog_extra: str, archive_extra: str) -> Path:
    """Repo real con origin/main; las filas `*_extra` viajan en el commit BASE
    (fuera de todo rango auditado: preexisten a la UNION)."""
    repo = tmp_path / "repo"
    (repo / ".agent" / "collaboration" / "_archive").mkdir(parents=True)
    (repo / ".agent" / "config").mkdir(parents=True)
    git(tmp_path, "init", "--bare", "origin.git")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "builder@example.com")
    git(repo, "config", "user.name", "Builder Test")
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    (repo / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"ticket_prefix": "WOT"}\n', encoding="utf-8"
    )
    (repo / BACKLOG_REL).write_text(HEADER + backlog_extra, encoding="utf-8")
    (repo / ARCHIVE_REL).write_text("# Archivo\n" + archive_extra, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(repo, "push", "-u", "origin", "main")
    return repo


class _RepoTemplate(NamedTuple):
    """Before: no template has been selected. During: store its root and manifest. After: expose immutable template metadata."""

    root: Path
    manifest: dict[str, str]


_REPO_TEMPLATES: dict[tuple[str, str], _RepoTemplate] = {}


def _repo_manifest(root: Path) -> dict[str, str]:
    """Before: root contains a fixture tree. During: hash every file below it. After: return relative POSIX paths and SHA-256 contents."""
    manifest = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            manifest[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return manifest


def _repo_template(backlog_extra: str, archive_extra: str) -> _RepoTemplate:
    """Before: the extra-row key may be absent from the cache. During: build and validate one external template. After: return its cached metadata."""
    key = (backlog_extra, archive_extra)
    template = _REPO_TEMPLATES.get(key)
    if template is not None:
        return template

    root = Path(tempfile.mkdtemp(prefix="backlog-tpl-"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GIT_CEILING_DIRECTORIES", str(root.parent))
        _build_repo(root, backlog_extra, archive_extra)
    template = _RepoTemplate(root, _repo_manifest(root))
    _REPO_TEMPLATES[key] = template
    return template


def _assert_repo_template_unchanged(template: _RepoTemplate) -> None:
    """Before: a template manifest was captured. During: compare it with disk. After: raise with every drifted path."""
    current = _repo_manifest(template.root)
    missing = sorted(set(template.manifest) - set(current))
    extra = sorted(set(current) - set(template.manifest))
    changed = sorted(
        path
        for path in set(template.manifest) & set(current)
        if template.manifest[path] != current[path]
    )
    if missing or extra or changed:
        details = []
        if missing:
            details.append(f"missing={missing}")
        if extra:
            details.append(f"extra={extra}")
        if changed:
            details.append(f"changed={changed}")
        raise AssertionError("repo template changed: " + ", ".join(details))


def init_repo(tmp_path: Path, backlog_extra: str = "", archive_extra: str = "") -> Path:
    """Repo real con origin/main; las filas `*_extra` viajan en el commit BASE
    (fuera de todo rango auditado: preexisten a la UNION).

    Llamar antes de parchear subprocess o el entorno de git, porque la primera
    llamada construye la plantilla compartida.
    """
    template = _repo_template(backlog_extra, archive_extra)
    _assert_repo_template_unchanged(template)
    tmp_path.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template.root / "repo", tmp_path / "repo")
    shutil.copytree(template.root / "origin.git", tmp_path / "origin.git")
    repo = tmp_path / "repo"
    git(repo, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    return repo


def backlog_surface(repo: Path) -> dict:
    n = cba._recount_surface(repo, {"path": BACKLOG_REL, "tipo": "backlog"}, None, repo)
    return {"path": BACKLOG_REL, "tipo": "backlog", "repo": "alta", "entradas": n}


def build_recibo(repo: Path, cid: str, row_text: str, corpus: list[dict]) -> dict:
    corpus_sha, _sin_pin, _reconto = cba.derive_corpus_sha(repo, corpus, None, repo)
    return {
        "recibo_version": 1,
        "candidato_id": cid,
        "candidato_contenido_sha": cba._sha(row_text.rstrip("\n").encode("utf-8")),
        "corpus": corpus,
        "corpus_sha": corpus_sha,
        "entradas_censadas": sum(s["entradas"] for s in corpus),
        "algoritmo": cba.ALGORITMO_REQUERIDO,
        "umbral": cba.UMBRAL_REQUERIDO,
        "veredicto_propuesta": {"tipo": "NUEVA", "ids": []},
        "vecinos": [{"id": "WOT-2026-069f", "score": 0.09}],
    }


def msg_with_recibo(subject: str, recibo: dict) -> str:
    line = json.dumps(recibo, ensure_ascii=False, separators=(",", ":"))
    return f"{subject}\n\nBACKLOG-ADMISSION-RECIBO: {line}\n"


def commit_alta(repo: Path, row_text: str, message: str) -> str:
    p = repo / BACKLOG_REL
    p.write_text(p.read_text(encoding="utf-8") + row_text, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def commit_alta_with_ficha(
    repo: Path, row_text: str, message: str, ticket: str, ficha_text: str
) -> str:
    """Commit a backlog row and its ficha as one admission.

    Before: ``repo`` is an initialized temporary git repository and the row
        is not yet present.
    During: writes the ficha and row, stages only those admission surfaces,
        and creates the alta commit.
    After: returns the full SHA of the commit containing both artifacts.
    """
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(ficha_text, encoding="utf-8")
    p = repo / BACKLOG_REL
    p.write_text(p.read_text(encoding="utf-8") + row_text, encoding="utf-8")
    git(repo, "add", BACKLOG_REL, str(ficha.relative_to(repo)))
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def _legacy_dir_children_at_rev(
    repo: Path, rev: str, relpath: str
) -> list[tuple[str, bytes]]:
    """Referencia local del contrato anterior, con un `git show` por Markdown."""
    out = cba.git(repo, "ls-tree", "-r", rev, "--", relpath)
    children: list[tuple[str, bytes]] = []
    for line in out.splitlines():
        if "\t" not in line:
            continue
        _meta, path = line.split("\t", 1)
        child_rel = path.strip()
        if child_rel.lower().endswith(".md"):
            content = cba.rev_content(repo, rev, child_rel)
            if content is not None:
                children.append((child_rel, content))
    return children


def _commit_collaboration(repo: Path, message: str) -> str:
    git(repo, "add", ".agent/collaboration")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def test_wot_2026_421c_batch_matches_legacy_across_revision_history(tmp_path):
    """421c c-01: anadidos, borrados y renombrados conservan rutas y bytes."""
    repo = init_repo(tmp_path)
    collab = repo / ".agent" / "collaboration"
    (collab / "alpha.md").write_bytes(b"alpha\r\nrev1\r")
    (collab / "beta.md").write_bytes(b"beta\nrev1\n")
    rev1 = _commit_collaboration(repo, "add alpha and beta")

    git(repo, "mv", ".agent/collaboration/beta.md", ".agent/collaboration/gamma.md")
    (collab / "alpha.md").write_bytes(b"alpha\nrev2\n")
    (collab / "delta.md").write_bytes(b"delta\r\nrev2\n")
    rev2 = _commit_collaboration(repo, "rename beta and add delta")

    (collab / "alpha.md").unlink()
    (collab / "gamma.md").unlink()
    (collab / "epsilon.md").write_bytes(b"epsilon\nrev3\n")
    rev3 = _commit_collaboration(repo, "delete and replace markdown")

    for revision in (rev1, rev2, rev3):
        assert cba._dir_children_at_rev(repo, revision, ".agent/collaboration") == (
            _legacy_dir_children_at_rev(repo, revision, ".agent/collaboration")
        )


def test_wot_2026_421c_batch_reduces_git_processes_and_singleton_is_not_worse(
    tmp_path, monkeypatch
):
    """421c c-03: 5 blobs usan 3 procesos; un blob queda en 2 como el legado."""
    repo = init_repo(tmp_path)
    collab = repo / ".agent" / "collaboration"
    for name in ("one.md", "two.md", "three.md"):
        (collab / name).write_text(name, encoding="utf-8")
    revision = _commit_collaboration(repo, "add batch fixture")

    calls: list[tuple[str, ...]] = []
    original_run = cba.subprocess.run

    def counted_run(args, *run_args, **run_kwargs):
        if args and args[0] == "git":
            calls.append(tuple(str(arg) for arg in args))
        return original_run(args, *run_args, **run_kwargs)

    monkeypatch.setattr(cba.subprocess, "run", counted_run)
    old = _legacy_dir_children_at_rev(repo, revision, ".agent/collaboration")
    old_count = len(calls)
    calls.clear()
    new = cba._dir_children_at_rev(repo, revision, ".agent/collaboration")
    new_count = len(calls)

    assert old == new
    assert old_count == 6
    assert new_count == 3
    assert new_count < old_count
    assert any("cat-file" in call and "--batch-check" in call for call in calls)
    assert any("cat-file" in call and "--batch" in call for call in calls)

    single_dir = repo / "single"
    single_dir.mkdir()
    (single_dir / "only.md").write_text("only\n", encoding="utf-8")
    git(repo, "add", "single/only.md")
    git(repo, "commit", "-m", "commit single fixture")
    single_revision = git(repo, "rev-parse", "HEAD").strip()
    calls.clear()
    old_single = _legacy_dir_children_at_rev(repo, single_revision, "single")
    old_single_count = len(calls)
    calls.clear()
    new_single = cba._dir_children_at_rev(repo, single_revision, "single")
    new_single_count = len(calls)
    assert old_single == new_single
    assert old_single_count == new_single_count == 2


def test_wot_2026_421c_family_findings_are_byte_identical(tmp_path, monkeypatch):
    """421c c-02: family_findings mantienen orden, motivos y veredicto."""
    repo = init_repo(tmp_path)
    collab = repo / ".agent" / "collaboration"
    (collab / "FICHA_WOT-2026-800a.md").write_text(
        _family_ficha("Admission", "Vuelo 1"), encoding="utf-8"
    )
    (collab / "FICHA_WOT-2026-801a.md").write_text(
        _family_ficha("admission", "vuelo 1"), encoding="utf-8"
    )
    revision = _commit_collaboration(repo, "add divergent family fichas")
    alta = [{"id": "WOT-2026-800a", "commit": revision}]
    batch = cba._dir_children_at_rev

    def run(method):
        monkeypatch.setattr(cba, "_dir_children_at_rev", method)
        return cba._apply_lens_and_primary_checks(
            repo,
            revision,
            alta,
            ["VEREDICTO GLOBAL: RECIBO_COHERENTE"],
            [],
            0,
        )

    monkeypatch.setattr(cba, "_is_ancestor", lambda *_args: False)
    legacy = run(_legacy_dir_children_at_rev)
    optimized = run(batch)
    assert legacy == optimized
    assert legacy[2]
    assert json.dumps(legacy[2], ensure_ascii=False, sort_keys=True).encode() == (
        json.dumps(optimized[2], ensure_ascii=False, sort_keys=True).encode()
    )


def test_wot_2026_421c_corpus_sha_is_byte_identical(tmp_path, monkeypatch):
    """421c c-04: huella y reconteo coinciden con la referencia anterior."""
    repo = init_repo(tmp_path)
    surface = repo / "surface"
    surface.mkdir()
    (surface / "first.md").write_text("first\n", encoding="utf-8")
    (surface / "second.md").write_text("second\n", encoding="utf-8")
    git(repo, "add", "surface")
    git(repo, "commit", "-m", "add corpus surface")
    revision = git(repo, "rev-parse", "HEAD").strip()
    corpus = [{"path": "surface", "repo": "alta", "tipo": "inbox"}]
    batch = cba._dir_children_at_rev

    monkeypatch.setattr(cba, "_dir_children_at_rev", _legacy_dir_children_at_rev)
    legacy = cba.derive_corpus_sha(repo, corpus, revision, repo)
    monkeypatch.setattr(cba, "_dir_children_at_rev", batch)
    optimized = cba.derive_corpus_sha(repo, corpus, revision, repo)

    assert legacy == optimized
    assert (
        json.dumps(legacy, ensure_ascii=False).encode()
        == json.dumps(optimized, ensure_ascii=False).encode()
    )


def primary_source_receipt(ticket: str = "WOT-2026-231c") -> str:
    return (
        "PRIMARY_SOURCE_CHECK:\n"
        "  estado: TIPIFICADA-FORMA\n"
        f"  candidato_id: {ticket}\n"
        "  semantica_certificada: false\n"
        "  comando: git ls-files AGENTS.md\n"
        "  cwd: .\n"
        "  root: .\n"
        "  fecha: 2026-11-25T13:00:00Z\n"
        "  rc: 0\n"
        "  universo:\n"
        "    README.md: 1\n"
        "  conteo_total: 1\n"
        "  citas:\n"
        "    - ruta: README.md\n"
        "      linea: 1\n"
        '      texto: "# repo"\n'
    )


def _allow_synthetic_primary_source_commit(
    monkeypatch, ticket: str, commit: str
) -> None:
    """Autoriza el SHA generado por un fixture sin cambiar la tabla canonica.

    Before: ``ticket`` pertenece al censo retroactivo y ``commit`` es el SHA
        generado por un repositorio git temporal del test.
    During: copia la tabla cerrada y sustituye solo el SHA del ticket del
        fixture por su prefijo de 12 caracteres.
    After: el test puede ejercitar la ruta de degradacion sobre ese commit
        sintetico, mientras que los tests de contrato siguen fijando la tabla
        versionada completa.
    """
    commits = dict(cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS)
    commits[ticket] = frozenset({commit[:12]})
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS", commits)


def normative_flt_ficha(receipt: str = "") -> str:
    return f"redactada_por: co\n## Files Likely Touched\n- AGENTS.md\n{receipt}"


def test_normative_flt_admission_requires_primary_source_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD: FLT normativo sin recibo falla y el recibo valido pasa."""
    ticket = "WOT-2026-231c"
    bad = init_repo(tmp_path / "bad")
    cutoff = git(bad, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    commit_alta_with_ficha(
        bad, row(ticket), "alta FLT sin recibo", ticket, normative_flt_ficha()
    )
    bad_code, bad_lines, _bad_skip, _bad_findings = cba._audit_closeout(
        bad, cutoff_sha=cutoff
    )
    assert bad_code == 1
    assert "PRIMARY_SOURCE_CHECK" in "\n".join(bad_lines)

    good = init_repo(tmp_path / "good")
    good_cutoff = git(good, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", good_cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", good_cutoff)
    good_candidate = row(ticket)
    good_receipt = build_recibo(good, ticket, good_candidate, [backlog_surface(good)])
    commit_alta_with_ficha(
        good,
        good_candidate,
        msg_with_recibo("alta FLT con recibo", good_receipt),
        ticket,
        normative_flt_ficha(primary_source_receipt(ticket)),
    )
    good_code, good_lines, _good_skip, _good_findings = cba._audit_closeout(
        good, cutoff_sha=good_cutoff
    )
    assert good_code == 0
    assert "PRIMARY_SOURCE_CHECK_CONFORME" in "\n".join(good_lines)


def test_normative_flt_receipt_mutation_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD: quitar el recibo y conservar la cita no abre la admision."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    ficha_mutada = normative_flt_ficha(
        "cita conservada: README.md linea 1 contiene '# repo'\n"
    )
    commit_alta_with_ficha(
        repo,
        row("WOT-2026-231d"),
        "alta FLT recibo quitado",
        "WOT-2026-231d",
        ficha_mutada,
    )
    code, lines, skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 1
    assert not skipped
    assert "PRIMARY_SOURCE_CHECK" in "\n".join(lines)


def test_primary_source_receipt_reads_the_committed_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    """La cita se valida contra el commit de alta, no contra el working tree posterior."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231f"
    candidate = row(ticket)
    commit_alta_with_ficha(
        repo,
        candidate,
        msg_with_recibo(
            "alta FLT con snapshot",
            build_recibo(repo, ticket, candidate, [backlog_surface(repo)]),
        ),
        ticket,
        normative_flt_ficha(primary_source_receipt(ticket)),
    )
    (repo / "README.md").write_text("# cambiado despues de la alta\n", encoding="utf-8")
    code, lines, _skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 0
    assert "PRIMARY_SOURCE_CHECK_CONFORME" in "\n".join(lines)


def test_primary_source_receipt_rejects_artifact_deleted_in_admission_commit(
    tmp_path: Path, monkeypatch
) -> None:
    """m-03: recibo intacto pero artefacto citado ausente en el commit => rojo."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", "unresolvable-lenses-cutoff")
    ticket = "WOT-2026-231h"
    candidate = row(ticket)
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(
        normative_flt_ficha(primary_source_receipt(ticket)), encoding="utf-8"
    )
    backlog = repo / BACKLOG_REL
    admission_receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + candidate, encoding="utf-8"
    )
    (repo / "README.md").unlink()
    git(repo, "add", "-A")
    git(
        repo,
        "commit",
        "-m",
        msg_with_recibo(
            "alta FLT con artefacto citado borrado",
            admission_receipt,
        ),
    )
    code, lines, _skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 1
    output = "\n".join(lines)
    assert "no existe en disco" in output


@pytest.mark.parametrize("with_receipt", [False, True])
def test_primary_source_cutoff_exempts_history_before_cutoff(
    tmp_path: Path, monkeypatch, with_receipt: bool
) -> None:
    """m-06: historia anterior al cutoff queda exenta, con y sin recibo."""
    repo = init_repo(tmp_path / ("repo-with" if with_receipt else "repo-without"))
    cutoff_parent = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-231i"
    ficha_text = normative_flt_ficha(
        primary_source_receipt(ticket) if with_receipt else ""
    )
    commit_alta_with_ficha(
        repo,
        row(ticket),
        msg_with_recibo(
            "alta historica antes del cutoff",
            build_recibo(repo, ticket, row(ticket), [backlog_surface(repo)]),
        ),
        ticket,
        ficha_text,
    )
    (repo / "cutoff-marker.txt").write_text("cutoff\n", encoding="utf-8")
    git(repo, "add", "cutoff-marker.txt")
    git(repo, "commit", "-m", "establecer cutoff posterior")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    assert cutoff != cutoff_parent
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", "unresolvable-lenses-cutoff")
    code, lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 0
    assert not any(
        f.get("clave")
        in {
            cba.VER_PRIMARY_SOURCE_CONFORME,
            cba.VER_PRIMARY_SOURCE_NO_CONFORME,
        }
        and f.get("candidato_id") == ticket
        for f in findings
    )
    assert "PRIMARY_SOURCE_CHECK" not in "\n".join(lines)


@pytest.mark.parametrize("with_receipt", [False, True])
def test_primary_source_cutoff_divergent_branch_is_explicitly_skipped(
    tmp_path: Path, monkeypatch, with_receipt: bool
) -> None:
    """m-06: rama divergente se declara SKIP y no exige recibo, con y sin él."""
    repo = init_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-b", "cutoff-line")
    (repo / "cutoff-marker.txt").write_text("cutoff\n", encoding="utf-8")
    git(repo, "add", "cutoff-marker.txt")
    git(repo, "commit", "-m", "establecer cutoff en otra rama")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "main")
    assert git(repo, "rev-parse", "HEAD").strip() == base
    ticket = "WOT-2026-231j"
    candidate = row(ticket)
    commit_alta_with_ficha(
        repo,
        candidate,
        msg_with_recibo(
            "alta en rama divergente",
            build_recibo(repo, ticket, candidate, [backlog_surface(repo)]),
        ),
        ticket,
        normative_flt_ficha(primary_source_receipt(ticket) if with_receipt else ""),
    )
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", "unresolvable-lenses-cutoff")
    code, lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 0
    assert not any(
        f.get("clave")
        in {
            cba.VER_PRIMARY_SOURCE_CONFORME,
            cba.VER_PRIMARY_SOURCE_NO_CONFORME,
        }
        and f.get("candidato_id") == ticket
        for f in findings
    )
    assert "PRIMARY_SOURCE_CHECK no aplicado" in "\n".join(lines)


def test_primary_source_cutoff_unresolvable_is_named_skip(
    tmp_path: Path, monkeypatch
) -> None:
    """m-06: cutoff no resoluble produce SKIP nombrado, nunca verde silencioso."""
    repo = init_repo(tmp_path / "repo")
    ticket = "WOT-2026-231k"
    candidate = row(ticket)
    commit_alta_with_ficha(
        repo,
        candidate,
        msg_with_recibo(
            "alta sin cutoff resoluble",
            build_recibo(repo, ticket, candidate, [backlog_surface(repo)]),
        ),
        ticket,
        normative_flt_ficha(),
    )
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", "deadbeef-unresolvable")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", "unresolvable-lenses-cutoff")
    code, lines, _skipped, _findings = cba._audit_closeout(
        repo, cutoff_sha="deadbeef-unresolvable"
    )
    assert code == 0
    assert (
        "SKIP: corte no resoluble o no ancestro; PRIMARY_SOURCE_CHECK no aplicado"
        in lines
    )


def test_decision_marker_admission_requires_primary_source_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    """DoD: DECISION DE PROCESO: es el disparador principal del recibo."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    ficha = "redactada_por: co\nDECISION DE PROCESO: activar barrido\n"
    commit_alta_with_ficha(
        repo, row("WOT-2026-231e"), "alta decision sin recibo", "WOT-2026-231e", ficha
    )
    code, lines, skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 1
    assert not skipped
    assert "trigger=DECISION DE PROCESO:" in "\n".join(lines)


def test_decision_marker_admission_with_primary_source_receipt_passes(
    tmp_path: Path, monkeypatch
) -> None:
    """m-02: el trigger (a) con recibo válido pasa."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231l"
    candidate = row(ticket)
    commit_alta_with_ficha(
        repo,
        candidate,
        msg_with_recibo(
            "alta decision con recibo",
            build_recibo(repo, ticket, candidate, [backlog_surface(repo)]),
        ),
        ticket,
        "redactada_por: co\nDECISION DE PROCESO: activar barrido\n"
        + primary_source_receipt(ticket),
    )
    code, lines, _skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 0
    assert "PRIMARY_SOURCE_CHECK_CONFORME" in "\n".join(lines)


def test_primary_source_receipt_repo_motor_resolution_is_fail_closed(
    tmp_path: Path, monkeypatch
) -> None:
    """m-04: una alta repo_motor usa el motor enlazado y falla sin enlace."""
    repo = init_repo(tmp_path / "repo")
    motor = tmp_path / "motor"
    motor.mkdir()
    git(motor, "init", "-b", "main")
    git(motor, "config", "user.email", "test@example.com")
    git(motor, "config", "user.name", "Test")
    source = motor / "motor_src" / "evidencia.md"
    source.parent.mkdir()
    source.write_text("linea uno\n", encoding="utf-8")
    git(motor, "add", "motor_src/evidencia.md")
    git(motor, "commit", "-m", "evidencia")

    link = repo / ".agent" / "config" / "motor_destination_link.json"
    link.write_text(json.dumps({"motor_root": str(motor)}) + "\n", encoding="utf-8")
    git(repo, "add", str(link.relative_to(repo)))
    git(repo, "commit", "-m", "enlazar motor")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)

    ticket = "WOT-2026-231t"
    receipt = (
        "delivery_authority: repo_motor\n"
        "PRIMARY_SOURCE_CHECK:\n"
        "  estado: TIPIFICADA-FORMA\n"
        "  semantica_certificada: false\n"
        "  comando: git ls-tree\n"
        "  cwd: .\n"
        "  root: .\n"
        "  fecha: 2026-12-06\n"
        "  rc: 0\n"
        f"  candidato_id: {ticket}\n"
        "  universo:\n"
        "    motor_src: 1\n"
        "  conteo_total: 1\n"
        "  citas:\n"
        "    - ruta: motor_src/evidencia.md\n"
        "      linea: 1\n"
        '      texto: "linea uno"\n'
    )
    candidate = row(ticket)
    commit = commit_alta_with_ficha(
        repo,
        candidate,
        "alta repo_motor",
        ticket,
        _primary_trigger_ficha(receipt),
    )

    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_CONFORME

    link.write_text("{}\n", encoding="utf-8")
    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME

    # m-05 en la RUTA DE ADMISION: forzar measurement_root=base_dir en la rama
    # repo_motor invierte el control positivo de m-04 (CONFORME -> NO_CONFORME)
    # y al restaurar vuelve a CONFORME (mutante literal, no desvio de autoridad).
    from scripts import check_process_decision_search as guard

    link.write_text(json.dumps({"motor_root": str(motor)}) + "\n", encoding="utf-8")
    real_scope = guard._resolve_measurement_scope
    monkeypatch.setattr(
        guard,
        "_resolve_measurement_scope",
        lambda text_, receipt_, base_dir_, motor_dir_, revision_, **kw: (
            base_dir_,
            revision_,
            None,
        ),
    )
    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME

    # Restaura SOLO el resolvedor: un monkeypatch.undo() reventaria tambien los
    # setattr de cutoff de este test y el finding devolveria None por ancestro
    # no resoluble en vez de probar la inversion del veredicto.
    monkeypatch.setattr(guard, "_resolve_measurement_scope", real_scope)
    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_CONFORME


def test_primary_source_repo_motor_without_link_never_measures_destination(
    tmp_path: Path, monkeypatch
) -> None:
    """m-02/m-04: sin motor resoluble y con las raices PRESENTES en el destino,
    un recibo repo_motor falla cerrado con causa nombrada.

    Hueco cazado por las dos lentes P34: el fallback antiguo media el destino
    cuando las raices existian ahi y daba un falso CONFORME (AGENTS.md existe en
    ambos repos, asi que el borde es alcanzable en la admision real).
    """
    repo = init_repo(tmp_path / "repo")
    # El destino CONTIENE la raiz citada (presente tambien en el motor).
    (repo / "AGENTS.md").write_text(
        "# AGENTS.md - Instrucciones transversales\n", encoding="utf-8"
    )
    git(repo, "add", "AGENTS.md")
    git(repo, "commit", "-m", "agents")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)

    ticket = "WOT-2026-231t"
    # init_repo deja un link SIN motor_root: resolve_motor_root -> None.
    receipt = (
        "delivery_authority: repo_motor\n"
        "PRIMARY_SOURCE_CHECK:\n"
        "  estado: TIPIFICADA-FORMA\n"
        "  semantica_certificada: false\n"
        "  comando: git ls-tree\n"
        "  cwd: .\n"
        "  root: .\n"
        "  fecha: 2026-12-06\n"
        "  rc: 0\n"
        f"  candidato_id: {ticket}\n"
        "  universo:\n"
        "    AGENTS.md: 1\n"
        "  conteo_total: 1\n"
        "  citas:\n"
        "    - ruta: AGENTS.md\n"
        "      linea: 1\n"
        '      texto: "# AGENTS.md - Instrucciones transversales"\n'
    )
    commit = commit_alta_with_ficha(
        repo,
        row(ticket),
        "alta repo_motor sin link",
        ticket,
        _primary_trigger_ficha(receipt),
    )

    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
    assert any(
        "no se pudo resolver el motor" in motivo for motivo in finding["motivos"]
    ), finding["motivos"]


def test_primary_source_receipt_from_other_admission_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    """m-04: un recibo ligado al ID A no puede certificar el alta B."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-231g"
    candidate = row(ticket)
    commit_alta_with_ficha(
        repo,
        candidate,
        msg_with_recibo(
            "alta con recibo de otro ID",
            build_recibo(repo, ticket, candidate, [backlog_surface(repo)]),
        ),
        ticket,
        normative_flt_ficha(primary_source_receipt("WOT-2026-231a")),
    )
    code, lines, _skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 1
    assert "no esta ligado a la alta WOT-2026-231g" in "\n".join(lines)


def run_guard(repo: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(GUARD), "--git-root", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


@pytest.mark.parametrize("value", ["codex", "claude", "texto libre"])
def test_mutation_redactada_por_outside_vocabulary_is_red_and_co_is_green(
    tmp_path: Path, monkeypatch, value: str
) -> None:
    """MUTATION: c-14 rejects every outside value while co remains positive.

    Before: each temporary repo has a post-cutoff alta with a coherent receipt.
    During: the ficha in the alta commit uses the parameterized invalid value;
        a second repo provides the positive ``co`` control.
    After: only the invalid admission is red and its cause is explicit.
    """
    ticket = "WOT-2026-161x"
    bad = init_repo(tmp_path / "bad")
    cutoff = git(bad, "rev-parse", "HEAD").strip()
    candidate = row(ticket)
    receipt = build_recibo(bad, ticket, candidate, [backlog_surface(bad)])
    commit_alta_with_ficha(
        bad,
        candidate,
        msg_with_recibo("alta invalid", receipt),
        ticket,
        f"redactada_por: {value}\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    bad_code, _bad_lines, _bad_skip, bad_findings = cba._audit_closeout(
        bad, cutoff_sha=cutoff
    )
    assert bad_code == 1
    assert any(
        finding.get("causa") == cba.CAUSA_VALOR_FUERA_VOCAB for finding in bad_findings
    )

    good = init_repo(tmp_path / "good")
    good_cutoff = git(good, "rev-parse", "HEAD").strip()
    good_receipt = build_recibo(good, ticket, candidate, [backlog_surface(good)])
    commit_alta_with_ficha(
        good,
        candidate,
        msg_with_recibo("alta co", good_receipt),
        ticket,
        "redactada_por: co\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", good_cutoff)
    good_code, _good_lines, _good_skip, good_findings = cba._audit_closeout(
        good, cutoff_sha=good_cutoff
    )
    assert good_code == 0
    assert any(
        finding.get("clave") == cba.LENTES_TR_CONFORME for finding in good_findings
    )


def test_mutation_ficha_contract_messages_are_distinct_in_function_and_cli(
    tmp_path: Path, capsys
) -> None:
    """MUTATION: each contract cause has a distinct actionable CLI message."""
    all_causes = (
        cba.CAUSA_CLAVE_AUSENTE,
        cba.CAUSA_CLAVE_DUPLICADA,
        cba.CAUSA_VALOR_FUERA_VOCAB,
    )
    bare_key = "redactada_por\ntriador_modelo: kilo|nan/gemma4\n"
    rc_bare, lines_bare, _bare_value, cause_bare = cba.check_ficha_contract(bare_key)
    assert rc_bare == 1 and cause_bare == cba.CAUSA_CLAVE_AUSENTE
    assert "':'" in "\n".join(lines_bare)
    fichas = {
        cba.CAUSA_CLAVE_AUSENTE: "redactado_por: co\n",
        cba.CAUSA_CLAVE_DUPLICADA: "redactada_por: co\nredactada_por: co\n",
        cba.CAUSA_VALOR_FUERA_VOCAB: "redactada_por: codex\n",
    }
    function_messages: list[str] = []
    cli_messages: list[str] = []
    for cause, text in fichas.items():
        rc, lines, _value, actual = cba.check_ficha_contract(text)
        assert rc == 1 and actual == cause
        message = "\n".join(lines)
        assert cba.FICHA_CONTRACT_REL in message
        assert f"CAUSA {cause}" in message
        assert not any(
            f"CAUSA {other}" in message for other in all_causes if other != cause
        )
        function_messages.append(message)

        path = tmp_path / f"{cause}.md"
        path.write_text(text, encoding="utf-8")
        assert cba.main(["--check-ficha", str(path)]) == 1
        output = capsys.readouterr().out
        assert cba.FICHA_CONTRACT_REL in output
        cli_messages.append(output)
    assert len(set(function_messages)) == len(function_messages)
    assert len(set(cli_messages)) == len(cli_messages)

    rc, lines, value, cause = cba.check_ficha_contract("redactada_por: CO\n")
    assert rc == 0 and value == "co" and cause is None
    assert len(lines) == 2
    assert all("CAUSA" not in line for line in lines)


def test_mutation_c14_reads_ficha_from_alta_commit_not_worktree(tmp_path, monkeypatch):
    """MUTATION: c-14 uses the alta commit, including archive and absence cases."""
    ticket = "WOT-2026-161x"

    invalid = init_repo(tmp_path / "invalid")
    cutoff = git(invalid, "rev-parse", "HEAD").strip()
    commit_alta_with_ficha(
        invalid, row(ticket), "alta", ticket, "redactada_por: codex\n"
    )
    _write_ficha(invalid, ticket, "redactada_por: co\n")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    rc, _lines, _skip, findings = cba._audit_closeout(invalid, cutoff_sha=cutoff)
    assert rc == 1
    assert any(f.get("causa") == cba.CAUSA_VALOR_FUERA_VOCAB for f in findings)

    archived = init_repo(tmp_path / "archived")
    archived_cutoff = git(archived, "rev-parse", "HEAD").strip()
    archived_candidate = row(ticket)
    archived_receipt = build_recibo(
        archived, ticket, archived_candidate, [backlog_surface(archived)]
    )
    commit_alta_with_ficha(
        archived,
        archived_candidate,
        msg_with_recibo("alta", archived_receipt),
        ticket,
        "redactada_por: co\n",
    )
    ficha = archived / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    archive_path = archived / ".agent" / "collaboration" / "_archive" / ficha.name
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    ficha.replace(archive_path)
    git(archived, "add", ".agent/collaboration")
    git(archived, "commit", "-m", "archive ficha")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", archived_cutoff)
    rc, _lines, _skip, findings = cba._audit_closeout(
        archived, cutoff_sha=archived_cutoff
    )
    assert rc == 0
    assert not any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings)

    absent = init_repo(tmp_path / "absent")
    absent_cutoff = git(absent, "rev-parse", "HEAD").strip()
    commit_alta(absent, row(ticket), "alta sin ficha")
    _write_ficha(absent, ticket, "redactada_por: co\n")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", absent_cutoff)
    rc, _lines, _skip, findings = cba._audit_closeout(absent, cutoff_sha=absent_cutoff)
    assert rc == 1
    assert any(f.get("causa") == cba.CAUSA_FICHA_NO_PRESENTE for f in findings)


def test_mutation_c14_and_cli_call_same_public_contract_function(tmp_path, monkeypatch):
    """MUTATION: both production paths call the public contract function."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161x"
    ficha_text = FICHA_CARRIL_CONFORME
    commit_alta_with_ficha(repo, row(ticket), "alta", ticket, ficha_text)
    original = cba.check_ficha_contract
    calls: list[str] = []

    def spy(text: str):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(cba, "check_ficha_contract", spy)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert ficha_text in calls

    path = tmp_path / "ficha.md"
    path.write_text(ficha_text, encoding="utf-8")
    assert cba.main(["--check-ficha", str(path)]) == 0
    assert calls[-1] == ficha_text


def test_m09_c14_keeps_grandfathering_without_carril_call(tmp_path, monkeypatch):
    """m-09: closeout keeps c-14 orthogonal; only --check-ficha checks carril."""
    repo = init_repo(tmp_path / "repo")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-246a"
    ficha_text = "redactada_por: co\n"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    commit_alta_with_ficha(
        repo,
        candidate,
        msg_with_recibo("alta co sin carril", receipt),
        ticket,
        ficha_text,
    )
    calls: list[str] = []
    original = cba.check_ficha_carril

    def spy(text: str):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(cba, "check_ficha_carril", spy)
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, _lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert code == 0
    assert calls == []
    assert any(
        finding.get("veredicto") == cba.LENTES_TR_CONFORME for finding in findings
    )

    path = tmp_path / "ficha.md"
    path.write_text(ficha_text, encoding="utf-8")
    assert cba.main(["--check-ficha", str(path)]) == 1
    assert len(calls) == 1


def test_m01_to_m06_check_ficha_carril_contract_and_cli(tmp_path: Path, capsys) -> None:
    """m-01..m-06: enforce the header vocabulary and exact L1-L10 table."""
    valid = FICHA_CARRIL_CONFORME
    cases = (
        (
            "ausente",
            valid.replace("carril: E\n", "", 1),
            cba.CAUSA_CARRIL_AUSENTE,
            "pilar P42",
        ),
        (
            "valor",
            valid.replace("carril: E", "carril: X", 1),
            cba.CAUSA_CARRIL_FUERA_VOCAB,
            "E-ficha",
        ),
        (
            "duplicado",
            valid.replace("carril: E\n", "carril: E\ncarril: E\n", 1),
            cba.CAUSA_CARRIL_DUPLICADO,
            "carril: E",
        ),
        (
            "mayuscula",
            valid.replace("carril: E", "Carril: E", 1),
            cba.CAUSA_CARRIL_AUSENTE,
            "Carril: E",
        ),
        (
            "vineta",
            valid.replace("carril: E", "- carril: E", 1),
            cba.CAUSA_CARRIL_AUSENTE,
            "- carril: E",
        ),
        (
            "tabla",
            valid.replace("| L5 | cumple | medida |\n", "", 1),
            cba.CAUSA_TABLA_L1_L10_INCOMPLETA,
            "L5",
        ),
        (
            "tabla_repetida",
            valid.replace(
                "| L5 | cumple | medida |\n",
                "| L5 | cumple | medida |\n| L5 | cumple | medida |\n",
                1,
            ),
            cba.CAUSA_TABLA_L1_L10_INCOMPLETA,
            "L5",
        ),
        (
            "tabla_sin_estado",
            valid.replace("| L5 | cumple | medida |\n", "| L5 |  | medida |\n", 1),
            cba.CAUSA_TABLA_L1_L10_INCOMPLETA,
            "L5",
        ),
    )
    for name, text, expected_cause, detail in cases:
        rc, lines, _value, cause = cba.check_ficha_carril(text)
        output = "\n".join(lines)
        assert rc == 1, name
        assert cause == expected_cause, name
        assert expected_cause in output
        assert "P42" in output
        assert cba.FICHA_CONTRACT_REL in output
        assert "--check-ficha" in output
        assert detail in output

        path = tmp_path / f"{name}.md"
        path.write_text(text, encoding="utf-8")
        assert cba.main(["--check-ficha", str(path)]) == 1
        cli_output = capsys.readouterr().out
        assert expected_cause in cli_output

    rc, lines, value, cause = cba.check_ficha_carril(valid)
    assert rc == 0
    assert value == "E"
    assert cause is None
    assert lines[0] == "VEREDICTO: CARRIL_FICHA_CONFORME"


@pytest.mark.parametrize("value", ("E-ficha", "X"))
def test_m02_valid_carril_vocabulary_is_exact(value: str) -> None:
    """m-02: only L, E, E-r and D are accepted as carril values."""
    text = FICHA_CARRIL_CONFORME.replace("carril: E", f"carril: {value}", 1)
    rc, _lines, actual, cause = cba.check_ficha_carril(text)
    assert rc == 1
    assert actual == value
    assert cause == cba.CAUSA_CARRIL_FUERA_VOCAB


@pytest.mark.parametrize("value", ("L", "E", "E-r", "D"))
def test_m02_valid_carril_values_pass(value: str) -> None:
    """m-02 positive controls: all four public carril values pass."""
    text = FICHA_CARRIL_CONFORME.replace("carril: E", f"carril: {value}", 1)
    rc, _lines, actual, cause = cba.check_ficha_carril(text)
    assert rc == 0
    assert actual == value
    assert cause is None


def test_m05_body_prose_does_not_count_as_header_carril() -> None:
    """m-05: a carril after the first level-two heading is not a header key."""
    late = "redactada_por: co\n## Carril\ncarril: E\n" + "".join(
        f"| L{i} | cumple | medida |\n" for i in range(1, 11)
    )
    prose = "redactada_por: co\nCarril: **E**\n" + "".join(
        f"| L{i} | cumple | medida |\n" for i in range(1, 11)
    )
    late_rc, _late_lines, _late_value, late_cause = cba.check_ficha_carril(late)
    prose_rc, _prose_lines, _prose_value, prose_cause = cba.check_ficha_carril(prose)
    assert late_rc == prose_rc == 1
    assert late_cause == prose_cause == cba.CAUSA_CARRIL_AUSENTE


def _definition_units(text: str) -> list[str]:
    """Split markdown into lexical paragraphs/list items for m-04."""
    units: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            if current:
                units.append(" ".join(current))
                current = []
            continue
        if re.match(r"^\s*(?:[-*+] |\d+[.)] )", line) and current:
            units.append(" ".join(current))
            current = []
        current.append(line.strip())
    if current:
        units.append(" ".join(current))
    return units


def test_mutation_redactada_por_has_one_lexical_source_and_derives_values():
    """MUTATION: only the rule defines the vocabulary; pointers do not count.

    DECLARED LIMIT: the detector is LEXICAL. A definition is a paragraph or list
    item naming the key plus at least two of the three values as words; a
    paraphrase that avoids those words is not seen.
    """
    root = Path(__file__).resolve().parents[2]
    universe = [root / "AGENTS.md", root / "CLAUDE.md"]
    for dirname in ("prompts", "skills", ".agent/rules"):
        universe.extend((root / dirname).rglob("*.md"))
    definition_files: set[Path] = set()
    for path in universe:
        if not path.is_file():
            continue
        for unit in _definition_units(path.read_text(encoding="utf-8")):
            folded = unit.casefold()
            if (
                "redactada_por" in folded
                and sum(
                    bool(re.search(rf"\b{token}\b", folded))
                    for token in cba.REDACTADA_POR_VALUES
                )
                >= 2
            ):
                definition_files.add(path)
    contract = root / cba.FICHA_CONTRACT_REL
    assert definition_files == {contract}
    assert not any(
        "redactada_por" in path.read_text(encoding="utf-8").casefold()
        and any(
            sum(
                bool(re.search(rf"\b{token}\b", unit.casefold()))
                for token in cba.REDACTADA_POR_VALUES
            )
            >= 2
            for unit in _definition_units(path.read_text(encoding="utf-8"))
        )
        for path in (
            root / "skills" / "backlog-admit" / "SKILL.md",
            root / "prompts" / "backlog_admit.md",
        )
    )
    for pointer in (
        root / "skills" / "backlog-admit" / "SKILL.md",
        root / "prompts" / "backlog_admit.md",
    ):
        assert cba.FICHA_CONTRACT_REL in pointer.read_text(encoding="utf-8")
    contract_line = next(
        line
        for line in contract.read_text(encoding="utf-8").splitlines()
        if line.startswith("Valores permitidos:")
    )
    assert tuple(re.findall(r"`([^`]+)`", contract_line)) == cba.REDACTADA_POR_VALUES

    mutation = "redactada_por: tr, co, im"
    assert any(
        "redactada_por" in unit.casefold()
        and sum(
            bool(re.search(rf"\b{token}\b", unit.casefold()))
            for token in cba.REDACTADA_POR_VALUES
        )
        >= 2
        for unit in _definition_units(mutation)
    )


def test_backlog_ficha_contract_residual_rule_is_single_source():
    """The m-06 residual rule appears once and only in its contract."""
    root = Path(__file__).resolve().parents[2]
    universe = [root / "AGENTS.md", root / "CLAUDE.md"]
    for dirname in ("prompts", "skills", ".agent/rules"):
        universe.extend((root / dirname).rglob("*.md"))
    hits = [
        path
        for path in universe
        if path.is_file()
        and "no se difiere" in path.read_text(encoding="utf-8").casefold()
        and "ticket" in path.read_text(encoding="utf-8").casefold()
        and "dueno" in path.read_text(encoding="utf-8").casefold()
    ]
    assert hits == [root / cba.FICHA_CONTRACT_REL]


def test_closeout_requires_redactada_por_marker_after_cutoff(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "bad")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    commit_alta_with_ficha(
        repo,
        row(ticket),
        "alta post corte",
        ticket,
        "autor_modelo: codex|gpt-5.6-luna\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code_bad, lines_bad, skipped_bad, findings_bad = cba._audit_closeout(
        repo, cutoff_sha=cutoff
    )
    repo_good = init_repo(tmp_path / "good")
    cutoff_good = git(repo_good, "rev-parse", "HEAD").strip()
    commit_alta_with_ficha(
        repo_good, row(ticket), "alta post corte", ticket, "redactada_por: co\n"
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff_good)
    code_good, _lines_good, skipped_good, findings_good = cba._audit_closeout(
        repo_good, cutoff_sha=cutoff_good
    )

    receipt_verdicts = {
        cba.VER_COHERENTE,
        cba.VER_SIN_RECIBO,
        cba.VER_CONCURRENTE,
    }
    bad_receipts = sum(f.get("veredicto") in receipt_verdicts for f in findings_bad)
    good_receipts = sum(f.get("veredicto") in receipt_verdicts for f in findings_good)
    bad_lenses = sum(
        f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings_bad
    )
    good_lenses = sum(
        f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings_good
    )
    assert code_bad == 1 and not skipped_bad
    assert code_good == 1 and not skipped_good
    assert bad_receipts == good_receipts
    assert bad_lenses >= 1 and good_lenses == 0
    assert "LENTES_TR_NO_CONFORME" in "\n".join(lines_bad)
    assert any(f.get("clave") == cba.LENTES_TR_CONFORME for f in findings_good)


def test_closeout_lens_failure_is_rc1_with_coherent_receipt(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "bad")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    candidate_row = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate_row, [surface])
    commit_alta_with_ficha(
        repo,
        candidate_row,
        msg_with_recibo("alta TR con recibo", recibo),
        ticket,
        "redactada_por: TR\ntriador_modelo: kilo|nan/gemma4\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)

    bad_code, bad_lines, bad_skipped, bad_findings = cba._audit_closeout(
        repo, cutoff_sha=cutoff
    )
    repo_good = init_repo(tmp_path / "good")
    cutoff_good = git(repo_good, "rev-parse", "HEAD").strip()
    surface_good = backlog_surface(repo_good)
    recibo_good = build_recibo(repo_good, ticket, candidate_row, [surface_good])
    commit_alta_with_ficha(
        repo_good,
        candidate_row,
        msg_with_recibo("alta TR con recibo", recibo_good),
        ticket,
        "redactada_por: co\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff_good)
    good_code, good_lines, good_skipped, good_findings = cba._audit_closeout(
        repo_good, cutoff_sha=cutoff_good
    )
    receipt_verdicts = {
        cba.VER_COHERENTE,
        cba.VER_SIN_RECIBO,
        cba.VER_CONCURRENTE,
    }
    bad_receipts = sum(f.get("veredicto") in receipt_verdicts for f in bad_findings)
    good_receipts = sum(f.get("veredicto") in receipt_verdicts for f in good_findings)
    bad_lenses = sum(
        f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in bad_findings
    )
    good_lenses = sum(
        f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in good_findings
    )
    assert bad_code == 1 and not bad_skipped
    assert good_code == 0 and not good_skipped
    bad_globals = [line for line in bad_lines if line.startswith("VEREDICTO GLOBAL")]
    assert len(bad_globals) == 1
    assert "FALLO" in bad_globals[0]
    assert "VEREDICTO GLOBAL: RECIBO_COHERENTE" not in bad_globals
    assert "VEREDICTO GLOBAL: FALLO" not in "\n".join(good_lines)
    assert bad_receipts == good_receipts
    assert bad_lenses >= 1 and good_lenses == 0
    assert cba.LENTES_TR_NO_CONFORME in cba.FAIL_VERDICTS


def test_closeout_lens_failure_keeps_single_existing_global_failure(
    tmp_path, monkeypatch
):
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    commit_alta_with_ficha(
        repo,
        row(ticket),
        "alta TR sin recibo",
        ticket,
        "redactada_por: TR\ntriador_modelo: kilo|nan/gemma4\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    globals_ = [line for line in lines if line.startswith("VEREDICTO GLOBAL")]
    assert code == 1 and not skipped
    assert len(globals_) == 1
    assert "FALLO" in globals_[0]
    assert "LENTES_TR_NO_CONFORME" in "\n".join(lines)
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings)


def test_closeout_lens_cutoff_sha_grandfather(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    ticket = "WOT-2026-161j"
    alta = commit_alta(repo, row(ticket), "alta pre corte")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", alta)
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha=alta)
    output = "\n".join(lines)
    assert code == 0 and not skipped
    assert "LENTES_TR_GRANDFATHERED" in output
    assert any(f.get("veredicto") == cba.LENTES_TR_GRANDFATHERED for f in findings)


def test_closeout_tr_ficha_without_lens_lines(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    commit_alta_with_ficha(
        repo,
        row(ticket),
        "alta TR sin lentes",
        ticket,
        "redactada_por: Tr\ntriador_modelo: kilo|nan/gemma4\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, _skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    output = "\n".join(lines)
    assert code == 1
    assert "ficha sin veredictos" in output
    assert "LENTES_TR_NO_CONFORME" in output


def test_closeout_im_marker_is_conforme_without_lenses(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    candidate_row = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate_row, [surface])
    commit_alta_with_ficha(
        repo,
        candidate_row,
        msg_with_recibo("alta IM", recibo),
        ticket,
        "redactada_por: im\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    output = "\n".join(lines)
    assert code == 0 and not skipped
    assert "LENTES_TR_CONFORME" in output
    assert any(f.get("veredicto") == cba.LENTES_TR_CONFORME for f in findings)


def test_closeout_duplicate_marker_is_not_conforme(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    candidate_row = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate_row, [surface])
    commit_alta_with_ficha(
        repo,
        candidate_row,
        msg_with_recibo("alta marcador duplicado", recibo),
        ticket,
        "redactada_por: co\nredactada_por: co\n",
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    output = "\n".join(lines)
    assert code == 1 and not skipped
    assert "LENTES_TR_NO_CONFORME" in output
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings)


def test_closeout_marker_without_separator_is_not_conforme(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "bad")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    candidate_row = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate_row, [surface])
    body = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/qwen3.8-flash|APPROVE\n"
    )
    commit_alta_with_ficha(
        repo,
        candidate_row,
        msg_with_recibo("alta marcador sin separador", recibo),
        ticket,
        "redactada_por\n" + body,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    bad_code, bad_lines, bad_skipped, bad_findings = cba._audit_closeout(
        repo, cutoff_sha=cutoff
    )
    repo_good = init_repo(tmp_path / "good")
    cutoff_good = git(repo_good, "rev-parse", "HEAD").strip()
    surface_good = backlog_surface(repo_good)
    recibo_good = build_recibo(repo_good, ticket, candidate_row, [surface_good])
    commit_alta_with_ficha(
        repo_good,
        candidate_row,
        msg_with_recibo("alta marcador sin separador", recibo_good),
        ticket,
        "redactada_por: TR\n" + body,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff_good)
    good_code, good_lines, good_skipped, good_findings = cba._audit_closeout(
        repo_good, cutoff_sha=cutoff_good
    )
    assert bad_code == 1 and not bad_skipped
    assert "LENTES_TR_NO_CONFORME" in "\n".join(bad_lines)
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in bad_findings)
    assert good_code == 0 and not good_skipped
    assert "LENTES_TR_CONFORME" in "\n".join(good_lines)
    assert "VEREDICTO GLOBAL: FALLO" not in "\n".join(good_lines)
    assert any(f.get("veredicto") == cba.LENTES_TR_CONFORME for f in good_findings)


def test_closeout_malformed_tr_lens_is_captured_as_nonconforme(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    candidate_row = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate_row, [surface])
    ficha = (
        "redactada_por: TR\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash\n"
    )
    commit_alta_with_ficha(
        repo,
        candidate_row,
        msg_with_recibo("alta lente mal formada", recibo),
        ticket,
        ficha,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    output = "\n".join(lines)
    assert code == 1 and not skipped
    assert "LENTES_TR_NO_CONFORME" in output
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings)


def test_closeout_rejects_redactada_por_outside_allowed_values(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    ficha = (
        "redactada_por: foo\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/qwen3.8-flash|APPROVE\n"
    )
    commit_alta_with_ficha(
        repo,
        row(ticket),
        "alta marcador invalido",
        ticket,
        ficha,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    output = "\n".join(lines)
    assert code == 1 and not skipped
    assert cba.CAUSA_VALOR_FUERA_VOCAB in output
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings)


def test_closeout_tr_conforme_is_positive_admission_control(tmp_path, monkeypatch):
    ticket = "WOT-2026-161v"
    assert frozenset({"APPROVE"}) == cba.LENSES_VERDICTS

    for index, marker in enumerate(("Tr", "TR", "tR")):
        repo = init_repo(tmp_path / f"case_{index}")
        cutoff = git(repo, "rev-parse", "HEAD").strip()
        candidate_row = row(ticket)
        surface = backlog_surface(repo)
        recibo = build_recibo(repo, ticket, candidate_row, [surface])
        commit_alta_with_ficha(
            repo,
            candidate_row,
            msg_with_recibo("alta TR conforme", recibo),
            ticket,
            f"redactada_por: {marker}\n"
            "triador_modelo: kilo|nan/gemma4\n"
            "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
            "lente_2: kilo|nan/qwen3.8-flash|APPROVE\n",
        )
        monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
        code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
        output = "\n".join(lines)
        assert code == 0 and not skipped
        assert "LENTES_TR_CONFORME" in output
        assert "VEREDICTO GLOBAL: FALLO" not in output
        assert any(f.get("veredicto") == cba.LENTES_TR_CONFORME for f in findings)


def test_closeout_tr_lens_verdict_set_and_pairwise_families(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "bad")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    candidate_row = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate_row, [surface])
    bad_ficha = (
        "redactada_por: TR\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|RECHAZO\n"
        "lente_2: opencode|glm5.3-flash|APPROVE\n"
    )
    commit_alta_with_ficha(
        repo,
        candidate_row,
        msg_with_recibo("alta TR lentes", recibo),
        ticket,
        bad_ficha,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, _skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    output = "\n".join(lines)
    assert code == 1
    assert "solo APPROVE cuenta" in output

    repo_good = init_repo(tmp_path / "good")
    cutoff_good = git(repo_good, "rev-parse", "HEAD").strip()
    surface_good = backlog_surface(repo_good)
    recibo_good = build_recibo(repo_good, ticket, candidate_row, [surface_good])
    good_ficha = (
        "redactada_por: TR\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/deepseek-v4-flash|APPROVE\n"
    )
    commit_alta_with_ficha(
        repo_good,
        candidate_row,
        msg_with_recibo("alta TR lentes", recibo_good),
        ticket,
        good_ficha,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff_good)
    code, lines, _skipped, findings = cba._audit_closeout(
        repo_good, cutoff_sha=cutoff_good
    )
    output = "\n".join(lines)
    globals_ = [line for line in lines if line.startswith("VEREDICTO GLOBAL")]
    assert code == 1
    assert "comparten familia" in output
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings)
    assert len(globals_) == 1 and "FALLO" in globals_[0]


def test_closeout_tr_lens_verdict_set_and_pairwise_families_triador_control(
    tmp_path, monkeypatch
):
    repo = init_repo(tmp_path / "bad")
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-161v"
    candidate_row = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate_row, [surface])
    bad_ficha = (
        "redactada_por: TR\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: kilo|nan/gemma4|APPROVE\n"
        "lente_2: nan_api|deepseek-v4-flash|APPROVE\n"
    )
    commit_alta_with_ficha(
        repo,
        candidate_row,
        msg_with_recibo("alta TR control", recibo),
        ticket,
        bad_ficha,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code_bad, lines_bad, _skipped, findings_bad = cba._audit_closeout(
        repo, cutoff_sha=cutoff
    )
    output_bad = "\n".join(lines_bad)
    globals_bad = [line for line in lines_bad if line.startswith("VEREDICTO GLOBAL")]
    assert code_bad == 1
    assert "comparte familia con el triador" in output_bad
    assert any(f.get("veredicto") == cba.LENTES_TR_NO_CONFORME for f in findings_bad)
    assert len(globals_bad) == 1 and "FALLO" in globals_bad[0]

    repo_good = init_repo(tmp_path / "good")
    cutoff_good = git(repo_good, "rev-parse", "HEAD").strip()
    surface_good = backlog_surface(repo_good)
    recibo_good = build_recibo(repo_good, ticket, candidate_row, [surface_good])
    good_ficha = (
        "redactada_por: TR\n"
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: kilo|nan/qwen3.8-flash|APPROVE\n"
    )
    commit_alta_with_ficha(
        repo_good,
        candidate_row,
        msg_with_recibo("alta TR control", recibo_good),
        ticket,
        good_ficha,
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff_good)
    code_good, lines_good, skipped_good, findings_good = cba._audit_closeout(
        repo_good, cutoff_sha=cutoff_good
    )
    output_good = "\n".join(lines_good)
    assert code_good == 0 and not skipped_good
    assert "LENTES_TR_CONFORME" in output_good
    assert "VEREDICTO GLOBAL: FALLO" not in output_good
    assert any(f.get("veredicto") == cba.LENTES_TR_CONFORME for f in findings_good)


def test_check_tr_lenses_dedup_pins_pairwise_over_unique_resolved():
    ficha = (
        "triador_modelo: kilo|nan/gemma4\n"
        "lente_1: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_2: nan_api|deepseek-v4-flash|APPROVE\n"
        "lente_3: kilo|nan/qwen3.8-flash|APPROVE\n"
    )
    rc, lines = cba.check_tr_lenses(ficha)
    assert rc == 0
    assert lines[0] == "VEREDICTO: LENTES_TR_CONFORME"


def test_closeout_missing_ficha_cutoff_semantics(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    commit_alta(repo, row("WOT-2026-161v"), "alta sin ficha")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    code, lines, _skipped, _findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    output = "\n".join(lines)
    assert code == 1
    assert cba.CAUSA_FICHA_NO_PRESENTE in output
    assert "LENTES_TR_NO_CONFORME" in output


def test_closeout_lens_cutoff_unresolvable_skip(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-161v"), "alta con corte no resoluble")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", "does-not-exist")
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha="")
    output = "\n".join(lines)
    assert code == 1 and not skipped
    assert output.count("SKIP: corte no resoluble o no ancestro; c-14 no aplicado") == 1
    assert "SIN_RECIBO" in output
    assert not any(f.get("clave", "").startswith("LENTES_") for f in findings)


def test_closeout_lens_cutoff_existing_non_ancestor_skip(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    git(repo, "switch", "-c", "sibling")
    (repo / "sibling.txt").write_text("sibling\n", encoding="utf-8")
    git(repo, "add", "sibling.txt")
    git(repo, "commit", "-m", "sibling cutoff")
    sibling_cutoff = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "switch", "main")
    commit_alta(repo, row("WOT-2026-161v"), "alta con corte hermano")
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", sibling_cutoff)
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha="")
    output = "\n".join(lines)
    marker = "SKIP: corte no resoluble o no ancestro; c-14 no aplicado"
    assert code == 1 and not skipped
    assert output.count(marker) == 1
    assert "SIN_RECIBO" in output
    assert not any(f.get("clave", "").startswith("LENTES_") for f in findings)


# Seccion D1: CLI, exit codes, denominadores y modos directos.


def test_help_exit_0() -> None:
    """M1: la interfaz se verifica ANTES de invocar; --help -> exit 0."""
    proc = subprocess.run(
        [sys.executable, str(GUARD), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    assert "--git-root" in proc.stdout


def test_constants_pinned() -> None:
    """F2.3: los literales del guard coinciden con los del contrato."""
    from scripts import backlog_db_compare as bdc

    assert cba.ALGORITMO_REQUERIDO == "backlog_db_compare"
    assert cba.UMBRAL_REQUERIDO == 0.12
    assert bdc.UMBRAL_DEFAULT == 0.12


def test_zero_commits_range_passes(tmp_path: Path) -> None:
    """D1: exit 0 incluye 0 altas en rango, con denominador publicado."""
    repo = init_repo(tmp_path)
    code, out = run_guard(repo)
    assert code == 0
    assert "0 commits en el rango" in out
    assert "0 altas que contrastar" in out


def test_json_report(tmp_path: Path) -> None:
    """D1: --json publica exit/lines/findings con veredicto mecanico."""
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-910a"), "alta sin recibo")
    proc = subprocess.run(
        [sys.executable, str(GUARD), "--git-root", str(repo), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 1
    report = json.loads(proc.stdout)
    assert report["exit"] == 1
    assert report["findings"][0]["veredicto"] == "SIN_RECIBO"
    assert report["findings"][0]["candidato_id"] == "WOT-2026-910a"


def test_recibo_file_modo_directo(tmp_path: Path) -> None:
    """D1: --recibo-file en modo directo (--base/--head) contrasta el recibo."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-911a", row("WOT-2026-911a"), [surface])
    commit_alta(repo, row("WOT-2026-911a"), "alta sin recibo en mensaje")
    base = git(repo, "merge-base", "origin/main", "HEAD").strip()
    head = git(repo, "rev-parse", "HEAD").strip()
    recibo_file = tmp_path / "recibo.json"
    recibo_file.write_text(json.dumps(recibo), encoding="utf-8")
    code, out = run_guard(
        repo, "--base", base, "--head", head, "--recibo-file", str(recibo_file)
    )
    assert code == 0, out
    assert "RECIBO_COHERENTE" in out


# Seccion DoD d: mutacion rojo y verde.


def test_alta_sin_recibo_es_rojo(tmp_path: Path) -> None:
    """DoD (d) ROJO: fila con id nuevo y sin recibo -> SIN_RECIBO, exit 1."""
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-905a"), "alta de ficha nueva")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "SIN_RECIBO" in out
    assert "WOT-2026-905a" in out
    assert "recibos encontrados: 0 en mensajes de commit" in out


def test_alta_con_recibo_coherente_es_verde(tmp_path: Path) -> None:
    """DoD (d) VERDE: la misma alta con recibo coherente pasa, y el informe
    publica el denominador de recibos."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-906a", row("WOT-2026-906a"), [surface])
    commit_alta(repo, row("WOT-2026-906a"), msg_with_recibo("alta con recibo", recibo))
    code, out = run_guard(repo)
    assert code == 0, out
    assert "VEREDICTO GLOBAL: RECIBO_COHERENTE" in out
    assert "recibos encontrados: 1 en mensajes de commit" in out


def test_merge_commit_no_marca_sin_recibo_un_id_ya_admitido_en_el_otro_padre(
    tmp_path: Path,
) -> None:
    """MERGE-AWARE (`_parent_row_ids`): el punto ciego real medido en el
    merge `952328d64f84` ("Merge origin/main (...) into vuelo-sin-limite").

    Reproduce la topologia exacta, incluido el detalle que la hace morder:
    las DOS ramas anaden una fila CADA UNA en la MISMA zona del fichero
    (final de tabla), asi que el merge no es un fast-forward trivial de un
    solo lado -- produce un CONFLICTO real que, al resolverse conservando
    ambas filas, deja un diff combinado (`git show` default `--cc`) con las
    DOS filas en el MISMO hunk: la propia (nueva, con recibo propio) marcada
    "+ " (anadida vs el OTRO padre) y la ajena (YA admitida en el otro
    padre, con recibo SUYO en un commit anterior de esa rama) marcada " +"
    (anadida vs el padre LOCAL). Sin conflicto real git omite el hunk del
    lado trivial del `--cc` por defecto y el punto ciego nunca se activa --
    medido aparte, no es el escenario que este test fija.

    `_parent_row_ids` con `sha^` (SIEMPRE el primer padre, tambien en un
    merge) solo ve los ids del padre local y clasifica el id ajeno como
    "nuevo" -- sin recibo propio en el mensaje del MERGE (que es un mensaje
    generico de `git merge`), sale SIN_RECIBO aunque el id ya tenga un
    recibo coherente en un commit anterior, real, de la otra rama. La union
    de TODOS los padres (el fix) lo reconoce como "ya existia en al menos
    uno" y no lo audita como alta nueva del merge.
    """
    repo = init_repo(tmp_path)

    surface = backlog_surface(repo)
    recibo_remoto = build_recibo(repo, "WOT-2026-907a", row("WOT-2026-907a"), [surface])
    commit_alta(
        repo, row("WOT-2026-907a"), msg_with_recibo("alta remota", recibo_remoto)
    )
    git(repo, "push", "origin", "main")  # otra sesion ya lo admitio y empujo

    git(repo, "checkout", "-b", "vuelo-local", "HEAD~1")  # diverge ANTES del alta
    surface_local = backlog_surface(repo)
    recibo_local = build_recibo(
        repo, "WOT-2026-908b", row("WOT-2026-908b"), [surface_local]
    )
    commit_alta(repo, row("WOT-2026-908b"), msg_with_recibo("alta local", recibo_local))

    try:
        git(
            repo, "merge", "--no-ff", "-m", "Merge origin/main into vuelo-local", "main"
        )
    except subprocess.CalledProcessError:
        # Conflicto real esperado (las dos ramas anaden al final de la misma
        # tabla): resuelve conservando AMBAS filas, orden determinista.
        p = repo / BACKLOG_REL
        p.write_text(
            HEADER + row("WOT-2026-908b") + row("WOT-2026-907a"), encoding="utf-8"
        )
        git(repo, "add", BACKLOG_REL)
        git(repo, "commit", "--no-edit")

    code, out = run_guard(repo)
    assert code == 0, out
    assert "SIN_RECIBO" not in out, out
    assert "WOT-2026-907a" not in out, out
    assert "WOT-2026-908b" in out
    assert "RECIBO_COHERENTE" in out


def test_merge_corpus_baseline_and_parent_ids_use_same_parent_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """111a: ambos caminos deben consultar todos los padres de un merge.

    El espia distingue el defecto incluso con un merge limpio: el baseline del
    corpus y `_parent_row_ids` tienen que observar exactamente las mismas dos
    revisiones, sin inferirlas desde los ids ni desde `git show --cc`.
    """
    repo = init_repo(tmp_path)
    sha = "merge-sha"
    parents = ["parent-a", "parent-b"]
    corpus_revisions: list[str | None] = []
    row_id_revisions: list[str] = []
    candidate = row("WOT-2026-111a")
    recibo = {
        "corpus": [{"path": "surface.md", "repo": "alta", "entradas": 1}],
        "corpus_sha": "corpus-sha",
        "candidato_contenido_sha": cba._sha(candidate.rstrip("\n").encode("utf-8")),
    }

    monkeypatch.setattr(cba, "_commit_parents", lambda _repo, _sha: parents)
    monkeypatch.setattr(cba, "_check_recibo_fields", lambda _recibo: [])

    def spy_derive(_repo, _surfaces, revision, _root):
        corpus_revisions.append(revision)
        return "corpus-sha", [], 1

    def spy_rev_content(_repo, revision, _relpath):
        row_id_revisions.append(revision)
        return b""

    monkeypatch.setattr(cba, "derive_corpus_sha", spy_derive)
    monkeypatch.setattr(cba, "rev_content", spy_rev_content)

    lines, _finding, _registro = cba._veredicto_con_recibo(
        repo,
        sha,
        "WOT-2026-111a",
        [candidate],
        "merge with receipt",
        recibo,
        [],
    )
    cba._parent_row_ids(repo, sha, ["surface.md"])

    assert "RECIBO_COHERENTE" in lines[0]
    assert set(corpus_revisions) == set(parents)
    assert set(row_id_revisions) == set(parents)
    assert set(corpus_revisions) == set(row_id_revisions)


def test_single_parent_count_mismatch_does_not_fabricate_corpus_sha_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """111a (correccion P38 1/3): el conteo y el corpus_sha se diagnostican
    por separado en un commit de un solo padre.

    Si solo el re-conteo falla pero `corpus_sha` SI coincide con el unico
    padre, debe aparecer UNICAMENTE el issue de re-conteo. El issue
    "corpus_sha no re-deriva" seria FALSO en este caso (MiMo/gemma4,
    2026-12-09): antes de este fix, `receipt_matches` exigia la conjuncion
    incluso para el mensaje de diagnostico, asi que un conteo erroneo
    "contaminaba" el mensaje del sha aunque este fuera correcto.
    """
    repo = init_repo(tmp_path)
    sha = "single-parent-sha"
    candidate = row("WOT-2026-111a")
    recibo = {
        "corpus": [{"path": "surface.md", "repo": "alta", "entradas": 1}],
        "corpus_sha": "corpus-sha-correcto",
        "candidato_contenido_sha": cba._sha(candidate.rstrip("\n").encode("utf-8")),
    }

    monkeypatch.setattr(cba, "_commit_parents", lambda _repo, _sha: [])
    monkeypatch.setattr(cba, "_check_recibo_fields", lambda _recibo: [])

    def spy_derive(_repo, _surfaces, _revision, _root):
        # conteo distinto de lo declarado (1), pero corpus_sha SI coincide.
        return "corpus-sha-correcto", [], 99

    monkeypatch.setattr(cba, "derive_corpus_sha", spy_derive)

    _lines, finding, _registro = cba._veredicto_con_recibo(
        repo,
        sha,
        "WOT-2026-111a",
        [candidate],
        "single parent con conteo erroneo",
        recibo,
        [],
    )

    assert finding["veredicto"] == cba.VER_INCOHERENTE
    motivos = finding["motivos"]
    assert any("re-conteo" in m for m in motivos)
    assert not any("corpus_sha no re-deriva" in m for m in motivos)


# Seccion DoD c: contraste del recibo, nunca confianza.


def test_n_incoherente_falla(tmp_path: Path) -> None:
    """DoD (c): el guard CONTRASTA, no cree: N declarado != N contado -> ROJO."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-907a", row("WOT-2026-907a"), [surface])
    recibo["corpus"][0]["entradas"] += 1
    recibo["entradas_censadas"] += 1
    commit_alta(repo, row("WOT-2026-907a"), msg_with_recibo("alta N mentiroso", recibo))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "RECIBO_INCOHERENTE" in out
    assert "re-conteo en la revision padre" in out


def test_campo_faltante_falla(tmp_path: Path) -> None:
    """DoD (c): recibo sin campo obligatorio -> RECIBO_INCOHERENTE."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-908a", row("WOT-2026-908a"), [surface])
    del recibo["umbral"]
    commit_alta(repo, row("WOT-2026-908a"), msg_with_recibo("alta sin umbral", recibo))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "RECIBO_INCOHERENTE" in out
    assert "umbral" in out


def test_corpus_cambiado_falla(tmp_path: Path) -> None:
    """DoD (c): corpus_sha que no re-deriva en la revision padre -> ROJO."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-909a", row("WOT-2026-909a"), [surface])
    recibo["corpus_sha"] = cba._sha(b"corpus inventado")
    commit_alta(repo, row("WOT-2026-909a"), msg_with_recibo("alta sha falso", recibo))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "RECIBO_INCOHERENTE" in out
    assert "corpus_sha no re-deriva" in out


# Seccion DoD e: controles negativos.


def test_id_solo_en_archive_no_dispara(tmp_path: Path) -> None:
    """D4: un id presente SOLO en el archive padre NO es alta nueva. La fila
    archivada viaja en el BASE: preexiste a la UNION que mira el guard. La
    reactivacion simultanea deja una duplicidad nueva del contrato de cola."""
    repo = init_repo(tmp_path, archive_extra=row("WOT-2026-920a", "archivada"))
    commit_alta(
        repo, row("WOT-2026-920a", "re-alta desde archive"), "vuelve del archive"
    )
    code, out = run_guard(repo)
    assert code == 1, out
    assert "altas detectadas: 0" in out
    assert "CONTRATO COLA VIVA" in out


def test_edicion_que_preserva_id_no_dispara(tmp_path: Path) -> None:
    """DoD (e): editar una fila existente preservando el id NO dispara. La fila
    original viaja en el BASE: solo la edicion esta en el rango."""
    repo = init_repo(tmp_path, backlog_extra=row("WOT-2026-921a", "titulo original"))
    (repo / BACKLOG_REL).write_text(
        HEADER + row("WOT-2026-921a", "titulo EDITADO"), encoding="utf-8"
    )
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "edita titulo de 921a")
    code, out = run_guard(repo)
    assert code == 0, out
    assert "altas detectadas: 0" in out


def test_mencion_de_id_en_prosa_no_dispara(tmp_path: Path) -> None:
    """WOT-2026-077a (cierre 2026-09-26): un ID ajeno mencionado en la PROSA de
    una fila (celda Titulo/Nota, nunca la celda Ticket) NO es alta nueva.

    Caso real que caza esto: ampliar la fila de un ticket existente con una
    nota tipo "se decidio NO dar de alta WOT-2026-XXXXx, se amplia esta fila
    en su lugar" -- el ID aparece en texto libre, no como ticket de la fila.
    Antes del fix, `row_line_ids`/`_row_ids_of_content` corrian el regex de
    ID sobre la FILA ENTERA (`canonical_ids(body)`), asi que ese ID mencionado
    colaba como "alta nueva sin recibo" y bloqueaba el cierre canonico de un
    ticket ajeno y limpio.
    """
    repo = init_repo(tmp_path, backlog_extra=row("WOT-2026-923a", "titulo original"))
    mentioning_row = (
        "| Media | WOT-2026-923a | titulo EDITADO [se decidio AMPLIAR esta "
        "fila en vez de dar de alta WOT-2026-923b, ver barrido de similitud] "
        "deliverable_type: code | s | pending | - | test | - |\n"
    )
    (repo / BACKLOG_REL).write_text(HEADER + mentioning_row, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "amplia 923a, menciona 923b en prosa")
    code, out = run_guard(repo)
    assert code == 0, out
    assert "altas detectadas: 0" in out
    assert "WOT-2026-923b" not in out


def test_mencion_de_id_en_prosa_padre_no_cancela_alta_hijo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-070x (caso espejo de 077a): un ID mencionado en la PROSA de una
    fila EXISTENTE (commit PADRE) no debe cancelar la deteccion de la alta REAL
    de ese mismo ID en un commit HIJO posterior.

    Antes del fix compartido (`_id_cells_of_row`, commit 034e16a), tanto
    `row_line_ids` (lado hijo) como `_row_ids_of_content` (lado padre, via
    `_parent_row_ids`) corrian el regex de ID sobre la fila ENTERA. Si el padre
    mencionaba el ID en prosa, ese ID se colaba en `pids` y `nuevos = added_ids
    - pids` restaba la alta real del hijo -> falso NEGATIVO.
    """
    repo = init_repo(tmp_path, backlog_extra=row("WOT-2026-923a", "titulo original"))

    # Commit PADRE: edita la fila existente para mencionar un ID nuevo en prosa
    # (celda Titulo, nunca la celda Ticket).
    mentioning_row_text = (
        "| Media | WOT-2026-923a | titulo EDITADO [se decidio AMPLIAR esta "
        "fila en vez de dar de alta WOT-2026-924b, ver barrido de similitud] "
        "deliverable_type: code | s | pending | - | test | - |\n"
    )
    (repo / BACKLOG_REL).write_text(HEADER + mentioning_row_text, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "amplia 923a, menciona 924b en prosa")

    # Commit HIJO: da de alta la fila REAL para ese mismo ID.
    commit_alta(repo, row("WOT-2026-924b"), "alta real de 924b")

    # 1. Comportamiento REAL (fix ya aplicado): la alta DEBE detectarse.
    code, out = run_guard(repo)
    assert "WOT-2026-924b" in out, f"La alta de 924b no fue detectada. Output: {out}"
    assert code == 0 or "SIN_RECIBO" in out, f"El guard fallo inesperadamente: {out}"

    # 2. MUTATION (control negativo): `run_guard` siempre lanza un subprocess
    # nuevo, asi que un monkeypatch directo sobre `cba._row_ids_of_content` NO
    # cruza la frontera del proceso. Para demostrar la mutacion, interceptamos
    # `subprocess.run` y ejecutamos `cba.main()` EN PROCESO (con stdout/stderr
    # redirigidos), donde el monkeypatch de `cba._row_ids_of_content` SI aplica.
    original_run = subprocess.run

    def fake_subprocess_run(args, **kwargs):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        if not (len(args) >= 2 and args[0] == sys.executable and args[1] == str(GUARD)):
            return original_run(args, **kwargs)
        out_buf, err_buf = StringIO(), StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            try:
                exit_code = cba.main(args[2:])
            except SystemExit as exc:
                exit_code = exc.code if exc.code is not None else 0
        return subprocess.CompletedProcess(
            args, exit_code, stdout=out_buf.getvalue(), stderr=err_buf.getvalue()
        )

    def row_ids_sin_restriccion_de_celda(content: bytes) -> set[str]:
        ids: set[str] = set()
        for line in cba.norm_newlines(content).decode("utf-8", "replace").splitlines():
            if line.lstrip().startswith("|"):
                ids.update(cba.ID_RE.findall(line))
        return ids

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(cba, "_row_ids_of_content", row_ids_sin_restriccion_de_celda)

    _code_mut, out_mut = run_guard(repo)
    assert "WOT-2026-924b" not in out_mut, (
        f"La mutacion no discrimina: la alta se detecto IGUAL sin el fix. "
        f"Output: {out_mut}"
    )


def test_alta_commiteada_con_staging_vacio_dispara(tmp_path: Path) -> None:
    """DoD (e): el staging NO es el rango: alta YA COMMITEADA con staging vacio
    dispara igual."""
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-922a"), "alta commiteada")
    assert git(repo, "diff", "--cached", "--name-only").strip() == ""
    code, out = run_guard(repo)
    assert code == 1, out
    assert "SIN_RECIBO" in out


def test_421b_audit_range_distinguishes_all_three_sin_recibo_causes(
    tmp_path: Path,
) -> None:
    """Las tres causas de SIN_RECIBO recorren la auditoria Git real y no colapsan.

    Before: cada repositorio temporal contiene una alta nueva con una variante
        de mensaje de recibo.
    During: ``audit_range`` procesa los commits y compara los tres motivos.
    After: las causas, explicaciones y lineas por-alta son diferenciables.
    """
    ticket = "WOT-2026-421b"
    foreign_id = "WOT-2026-888"
    subject = "alta diagnostico misma linea"
    cases = (
        (
            cba.CAUSA_SIN_MARCADOR,
            f"{subject}\n",
            "sin marcador BACKLOG-ADMISSION-RECIBO",
        ),
        (
            cba.CAUSA_JSON_NO_PARSEA,
            f"{subject}\n\nBACKLOG-ADMISSION-RECIBO: {{esto no es json\n",
            "el recibo esta presente pero no parsea como JSON",
        ),
        (
            cba.CAUSA_CANDIDATO_AJENO,
            f"{subject}\n\n"
            f"BACKLOG-ADMISSION-RECIBO: {json.dumps({'candidato_id': foreign_id})}\n",
            f"el recibo declara otro candidato_id {foreign_id!r}",
        ),
    )
    motivos: list[str] = []
    alta_lines_without_sha: list[str] = []

    for index, (causa, message, explanation) in enumerate(cases):
        repo = init_repo(tmp_path / f"audit-{index}", backlog_extra=row(foreign_id))
        base = git(repo, "rev-parse", "HEAD").strip()
        commit = commit_alta(repo, row(ticket), message)

        extra_recibos = (
            [{"candidato_id": foreign_id}] if causa == cba.CAUSA_SIN_MARCADOR else None
        )
        code, lines, findings = cba.audit_range(
            repo,
            base,
            commit,
            [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES],
            extra_recibos=extra_recibos,
        )

        finding = next(
            item
            for item in findings
            if item.get("candidato_id") == ticket
            and item.get("veredicto") == cba.VER_SIN_RECIBO
        )
        motivo = finding["motivos"][0]
        alta_line = next(line for line in lines if line.startswith(f"ALTA {ticket} "))
        assert code == 1
        assert f"causa={causa}: {explanation}" in motivo
        assert alta_line.endswith(f"(causa={causa})")
        motivos.append(motivo)
        alta_lines_without_sha.append(
            re.sub(r" en [0-9a-f]{12} ", " en <sha> ", alta_line)
        )

    assert len(set(motivos)) == 3
    assert len(set(alta_lines_without_sha)) == 3


def test_421b_audit_range_uses_json_precedence_and_first_foreign_candidate(
    tmp_path: Path,
) -> None:
    """Un JSON roto gana y, si no lo hay, se cita el primer candidato ajeno.

    Before: cada mensaje contiene dos marcadores validos o uno valido y uno roto.
    During: la auditoria pasa los marcadores por el helper de causa.
    After: JSON roto tiene precedencia y dos candidatos citan el primero.
    """
    ticket = "WOT-2026-421b"
    cases = (
        (
            "dos-ajenos",
            "alta con dos recibos ajenos\n\n"
            'BACKLOG-ADMISSION-RECIBO: {"candidato_id": "WOT-2026-888"}\n'
            'BACKLOG-ADMISSION-RECIBO: {"candidato_id": "WOT-2026-777"}\n',
            cba.CAUSA_CANDIDATO_AJENO,
            "el recibo declara otro candidato_id 'WOT-2026-888'",
        ),
        (
            "roto-gana",
            "alta con recibo roto y ajeno\n\n"
            'BACKLOG-ADMISSION-RECIBO: {"candidato_id": "WOT-2026-888"}\n'
            "BACKLOG-ADMISSION-RECIBO: {esto no es json\n",
            cba.CAUSA_JSON_NO_PARSEA,
            "el recibo esta presente pero no parsea como JSON",
        ),
    )

    for name, message, causa, expected in cases:
        repo = init_repo(tmp_path / name, backlog_extra=row("WOT-2026-888"))
        base = git(repo, "rev-parse", "HEAD").strip()
        commit = commit_alta(repo, row(ticket), message)
        _code, _lines, findings = cba.audit_range(
            repo, base, commit, [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES]
        )
        finding = next(
            item
            for item in findings
            if item.get("candidato_id") == ticket
            and item.get("veredicto") == cba.VER_SIN_RECIBO
        )
        motivo = finding["motivos"][0]
        assert f"causa={causa}: {expected}" in motivo
        if causa == cba.CAUSA_CANDIDATO_AJENO:
            assert "WOT-2026-777" not in motivo


def test_421b_causa_sin_recibo_ignores_missing_and_invalid_candidate_ids() -> None:
    """El helper busca el primer id valido y rechaza valores no utilizables.

    Before: se preparan marcadores JSON validos con claves ausentes o valores
        ``int``, ``None`` y cadena vacia.
    During: ``_causa_sin_recibo`` clasifica ambas secuencias.
    After: cita el primer id ajeno y explica la ausencia de un id declarable.
    """
    causa_ajeno, explicacion_ajeno = cba._causa_sin_recibo(
        [
            ({"corpus": []}, '{"corpus": []}'),
            ({"candidato_id": "WOT-2026-888"}, '{"candidato_id": ...}'),
        ]
    )
    causa_invalida, explicacion_invalida = cba._causa_sin_recibo(
        [
            ({"candidato_id": 123}, '{"candidato_id": 123}'),
            ({"candidato_id": None}, '{"candidato_id": null}'),
            ({"candidato_id": ""}, '{"candidato_id": ""}'),
        ]
    )

    assert causa_ajeno == cba.CAUSA_CANDIDATO_AJENO
    assert explicacion_ajeno == "el recibo declara otro candidato_id 'WOT-2026-888'"
    assert causa_invalida == cba.CAUSA_CANDIDATO_AJENO
    assert explicacion_invalida == "el recibo no declara candidato_id"


def test_421b_audit_range_explains_valid_receipt_without_candidate_id(
    tmp_path: Path,
) -> None:
    """Un JSON valido sin candidato_id no imprime None ni una cadena vacia.

    Before: el commit contiene un marcador JSON valido sin ``candidato_id``.
    During: ``audit_range`` audita la alta sin recibo resoluble.
    After: el motivo explica que el recibo no declara el campo.
    """
    repo = init_repo(tmp_path, backlog_extra=row("WOT-2026-888"))
    ticket = "WOT-2026-421b"
    base = git(repo, "rev-parse", "HEAD").strip()
    commit = commit_alta(
        repo,
        row(ticket),
        'alta sin candidato_id\n\nBACKLOG-ADMISSION-RECIBO: {"corpus": []}\n',
    )

    _code, _lines, findings = cba.audit_range(
        repo, base, commit, [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES]
    )
    finding = next(
        item
        for item in findings
        if item.get("candidato_id") == ticket
        and item.get("veredicto") == cba.VER_SIN_RECIBO
    )
    motivo = finding["motivos"][0]
    assert (
        f"causa={cba.CAUSA_CANDIDATO_AJENO}: el recibo no declara candidato_id"
        in motivo
    )
    assert "None" not in motivo
    assert "candidato_id ''" not in motivo


# Seccion D6: altas concurrentes deterministas.


def test_alta_concurrente_por_reintroduccion(tmp_path: Path) -> None:
    """D6-a: reintroducir un id ya anadido con recibo -> ALTA_CONCURRENTE,
    incluso cuando el segundo recibo es coherente."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo1 = build_recibo(repo, "WOT-2026-923a", row("WOT-2026-923a"), [dict(surface)])
    commit_alta(repo, row("WOT-2026-923a"), msg_with_recibo("alta 923a", recibo1))
    (repo / BACKLOG_REL).write_text(HEADER, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "retira 923a")
    recibo2 = build_recibo(repo, "WOT-2026-923a", row("WOT-2026-923a"), [surface])
    commit_alta(repo, row("WOT-2026-923a"), msg_with_recibo("re-alta 923a", recibo2))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "ALTA_CONCURRENTE" in out
    assert "reintroduccion del id WOT-2026-923a" in out


def test_alta_concurrente_por_solape_de_superficies(tmp_path: Path) -> None:
    """D6-b: corpus que no re-deriva Y alta anterior que toco una superficie
    declarada -> ALTA_CONCURRENTE (solape de superficies)."""
    repo = init_repo(tmp_path)
    (repo / "mem").mkdir()
    (repo / MEMORIA_REL).write_text('{"id": "x"}\n', encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "memoria inicial")
    memoria = {
        "path": MEMORIA_REL,
        "tipo": "memoria",
        "repo": "alta",
        "entradas": 1,
    }
    recibo_b = build_recibo(
        repo, "WOT-2026-924b", row("WOT-2026-924b"), [dict(memoria)]
    )
    surface = backlog_surface(repo)
    recibo_a = build_recibo(repo, "WOT-2026-924a", row("WOT-2026-924a"), [surface])
    p = repo / BACKLOG_REL
    p.write_text(p.read_text(encoding="utf-8") + row("WOT-2026-924a"), encoding="utf-8")
    obs = repo / MEMORIA_REL
    obs.write_text(obs.read_text(encoding="utf-8") + '{"id": "y"}\n', encoding="utf-8")
    git(repo, "add", BACKLOG_REL, MEMORIA_REL)
    git(repo, "commit", "-m", msg_with_recibo("alta 924a + memoria", recibo_a))
    commit_alta(repo, row("WOT-2026-924b"), msg_with_recibo("alta 924b", recibo_b))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "ALTA_CONCURRENTE" in out
    assert "toco superficies declaradas" in out
    assert MEMORIA_REL in out


def test_sin_solape_es_incoherente_no_concurrente(tmp_path: Path) -> None:
    """D6: desajuste NO atribuible a una alta anterior -> RECIBO_INCOHERENTE
    (re-barrido), nunca ALTA_CONCURRENTE."""
    repo = init_repo(tmp_path)
    (repo / "mem").mkdir()
    (repo / MEMORIA_REL).write_text('{"id": "x"}\n', encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "memoria inicial")
    memoria = {
        "path": MEMORIA_REL,
        "tipo": "memoria",
        "repo": "alta",
        "entradas": 1,
    }
    recibo_b = build_recibo(
        repo, "WOT-2026-925b", row("WOT-2026-925b"), [dict(memoria)]
    )
    surface = backlog_surface(repo)
    recibo_a = build_recibo(repo, "WOT-2026-925a", row("WOT-2026-925a"), [surface])
    commit_alta(repo, row("WOT-2026-925a"), msg_with_recibo("alta 925a", recibo_a))
    obs = repo / MEMORIA_REL
    obs.write_text(obs.read_text(encoding="utf-8") + '{"id": "y"}\n', encoding="utf-8")
    git(repo, "add", MEMORIA_REL)
    git(repo, "commit", "-m", "memoria crece sin altas")
    commit_alta(repo, row("WOT-2026-925b"), msg_with_recibo("alta 925b", recibo_b))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "RECIBO_INCOHERENTE" in out
    assert "ALTA_CONCURRENTE" not in out


# Seccion D5: revalidacion en el consumidor del alta.


def test_revalidate_mismo_corpus_verde(tmp_path: Path) -> None:
    """D5: --revalidate contra el corpus ACTUAL: mismo sha -> exit 0."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-926a", row("WOT-2026-926a"), [surface])
    recibo_file = tmp_path / "recibo.json"
    recibo_file.write_text(json.dumps(recibo), encoding="utf-8")
    code, out = run_guard(repo, "--revalidate", "--recibo", str(recibo_file))
    assert code == 0, out
    assert "RECIBO_COHERENTE (revalidate)" in out


def test_revalidate_corpus_cambiado_rojo(tmp_path: Path) -> None:
    """D5: corpus vivo distinto del recibo -> exit 1 con orden de re-barrido."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-927a", row("WOT-2026-927a"), [surface])
    recibo_file = tmp_path / "recibo.json"
    recibo_file.write_text(json.dumps(recibo), encoding="utf-8")
    code, out = run_guard(repo, "--revalidate", "--recibo", str(recibo_file))
    assert code == 0, out
    p = repo / BACKLOG_REL
    p.write_text(p.read_text(encoding="utf-8") + row("WOT-2026-927z"), encoding="utf-8")
    code, out = run_guard(repo, "--revalidate", "--recibo", str(recibo_file))
    assert code == 1, out
    assert "RECIBO_INCOHERENTE" in out
    assert "REHACE EL BARRIDO" in out


# Seccion D3 LIMIT: superficies externas declaradas.


def test_superficie_externa_no_recontada(tmp_path: Path) -> None:
    """D3 LIMIT: superficies repo:externo cuentan en la coherencia interna, NO
    se re-cuentan y el informe las lista como NO_RECONTADA."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    externa = {
        "path": "externo/mem.jsonl",
        "tipo": "memoria",
        "repo": "externo",
        "entradas": 3,
    }
    recibo = build_recibo(
        repo, "WOT-2026-928a", row("WOT-2026-928a"), [surface, externa]
    )
    commit_alta(repo, row("WOT-2026-928a"), msg_with_recibo("alta con externa", recibo))
    code, out = run_guard(repo)
    assert code == 0, out
    assert "RECIBO_COHERENTE" in out
    assert "NO_RECONTADA" in out
    assert "externo/mem.jsonl" in out


# Secciones F2.5, F2.6 y M1: forma del recibo y medicion fallida.


def test_vecinos_requeridos_con_2_entradas(tmp_path: Path) -> None:
    """F2.6: vecinos obligatorio NO vacio cuando entradas_censadas >= 2."""
    repo = init_repo(tmp_path)
    (repo / BACKLOG_REL).write_text(
        HEADER + row("WOT-2026-930x") + row("WOT-2026-930y"), encoding="utf-8"
    )
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "dos filas previas")
    surface = backlog_surface(repo)
    assert surface["entradas"] == 2
    recibo = build_recibo(repo, "WOT-2026-930a", row("WOT-2026-930a"), [surface])
    recibo["vecinos"] = []
    commit_alta(repo, row("WOT-2026-930a"), msg_with_recibo("alta sin vecinos", recibo))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "vecinos vacio con entradas_censadas >= 2" in out


def test_propuesta_semantica_sin_ids_falla(tmp_path: Path) -> None:
    """F2.5: propuesta semantica (tipo != NUEVA) exige ids canonicos no vacios."""
    repo = init_repo(tmp_path)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, "WOT-2026-931a", row("WOT-2026-931a"), [surface])
    recibo["veredicto_propuesta"] = {"tipo": "DUPLICADO_DE", "ids": []}
    commit_alta(
        repo, row("WOT-2026-931a"), msg_with_recibo("propuesta sin ids", recibo)
    )
    code, out = run_guard(repo)
    assert code == 1, out
    assert "RECIBO_INCOHERENTE" in out
    assert "propuesta DUPLICADO_DE sin ids" in out


def test_medicion_fallida_es_rc2_no_veredicto(tmp_path: Path) -> None:
    """M1/D1: git roto -> exit 2 con marcador MEDICION_FALLIDA, nunca veredicto."""
    repo = init_repo(tmp_path)
    code, out = run_guard(repo, "--base", "deadbeef" * 5, "--head", "HEAD")
    assert code == 2, out
    assert "MEDICION_FALLIDA" in out
    assert "VEREDICTO" not in out


def test_guard_es_read_only(tmp_path: Path) -> None:
    """El guard no escribe nada: el repo queda limpio tras auditar."""
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-932a"), "alta sin recibo")
    run_guard(repo)
    assert git(repo, "status", "--porcelain").strip() == ""


# Seccion D7: cableado y propagacion al closeout.


def test_wiring_skip_nombrado_sin_origin(tmp_path: Path) -> None:
    """D7: rango no resoluble (sin origin/main) -> SKIP nombrado, nunca verde
    mudo; sin backlog -> SKIP nombrado."""
    repo = tmp_path / "sin_origin"
    (repo / ".agent" / "collaboration").mkdir(parents=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "b@example.com")
    git(repo, "config", "user.name", "B")
    (repo / BACKLOG_REL).write_text(HEADER, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base sin origin")
    result = run_backlog_admission_check(repo)
    assert result.passed is True
    assert result.skipped is True
    assert "SKIP" in result.output

    sin_backlog = tmp_path / "sin_backlog"
    sin_backlog.mkdir()
    result = run_backlog_admission_check(sin_backlog)
    assert result.passed is True
    assert result.skipped is True
    assert "No backlog.md" in result.output


def test_closeout_git_timeout_is_medicion_fallida_not_skip(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un timeout al resolver el rango de closeout llega como rc 2 al CLI."""
    repo = init_repo(tmp_path)

    def resolve_timeout(_repo: Path) -> tuple[str, str]:
        raise cba.GitTimeoutError("git merge-base excedio el timeout")

    monkeypatch.setattr(cba, "resolve_default_range", resolve_timeout)

    rc = cba.main(["--git-root", str(repo)])

    assert rc == 2
    output = capsys.readouterr().out
    assert "MEDICION_FALLIDA" in output
    assert "SKIP" not in output


def test_wiring_propagacion_closeout(tmp_path: Path, monkeypatch) -> None:
    """D7/D8: con el gate nuevo como unico fallo, run_preflight_check
    (closeout_mode=True, sin --skip-gates) retorna 1; sin el fallo, 0; y fuera
    de closeout el gate no corre."""
    import scripts.prepush_check as pc

    ok = pc.CheckResult(name="stub", passed=True, output="", is_blocking=True)
    for fn in (
        "run_unblock_trace_check",
        "run_delivery_hygiene_check",
        "run_ruff_check",
        "run_ruff_format_check",
        "run_agent_controller_validate",
        "run_git_status_check",
        "run_backlog_contract_check",
        "run_ghost_ticket_ids_check",
        "run_contract_reconcile_check",
        "run_handoff_state_sha_check",
        "run_handoff_committed_check",
        "run_destination_pii_check",
        "run_closeout_reconciliation_check",
        "run_landed_evidence_shape_check",
        "run_motor_destination_integration_check",
        "run_contract_formation_check",
        "run_workspace_contract_formation_check",
        "run_batch_run_accounting_check",
        "run_seal_staleness_check",
        "run_distributable_planning_check",
        "run_guard_wiring_orphan_check",
        "run_prompt_wired_invocations_check",
        "run_loop_execution_check",
        "run_principal_freshness_check",
        "run_agent_write_enforced_check",
        "run_flight_plan_collision_check",
        "run_launch_prompt_paths_check",
        "run_arranques_index_check",
        "run_dec_receipt_check",
        "run_inbox_drainage_check",
        "run_portable_memory_archive_check",
        "run_validate_all",
    ):
        monkeypatch.setattr(pc, fn, lambda *a, **k: ok)

    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-940a"), "alta sin recibo")
    assert pc.run_preflight_check(repo, closeout_mode=True) == 1

    repo_limpio = init_repo(tmp_path / "limpio")
    assert pc.run_preflight_check(repo_limpio, closeout_mode=True) == 0

    assert pc.run_preflight_check(repo, closeout_mode=False) == 0


# Seccion WOT-2026-071a: grandfather-cutoff-sha.


def test_421b_grandfathered_sin_recibo_keeps_legacy_output_without_cause(
    tmp_path: Path,
) -> None:
    """La rama grandfathered conserva linea y motivo sin el desglose nuevo.

    Before: la alta temporal es ancestro del cutoff y no tiene recibo.
    During: ``audit_range`` la procesa por la rama grandfathered.
    After: linea y motivo mantienen exactamente el texto heredado sin causa.
    """
    repo = init_repo(tmp_path)
    ticket = "WOT-2026-421b"
    base = git(repo, "rev-parse", "HEAD").strip()
    commit = commit_alta(repo, row(ticket), "alta historica sin recibo")

    code, lines, findings = cba.audit_range(
        repo,
        base,
        commit,
        [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES],
        cutoff_sha=commit,
    )

    expected_line = (
        f"ALTA {ticket} en {commit[:12]} 'alta historica sin recibo' -> "
        "VEREDICTO: WARN_GRANDFATHERED (grandfathered pre-cutoff; "
        "censo 17/30 (57%) sin recibo)"
    )
    finding = next(item for item in findings if item.get("candidato_id") == ticket)
    assert code == 0
    assert expected_line in lines
    assert finding["motivos"] == [
        f"alta de id nuevo {ticket} en 'alta historica sin recibo' sin recibo de barrido; "
        "degradada a WARN_GRANDFATHERED (commit ancestro del cutoff SHA; "
        "censo 17/30 (57%) sin recibo)"
    ]
    assert "causa=" not in expected_line
    assert all("causa=" not in motivo for motivo in finding["motivos"])


def test_grandfather_cutoff_pre_cutoff_fails_without_flag(tmp_path: Path) -> None:
    """DoD b-i sin_fix: commit pre-cutoff sin recibo -> SIN_RECIBO, exit 1.

    Sin el flag, el guard se comporta igual que antes: cualquier alta sin
    recibo falla, independientemente de si el commit es ancestro de dd5570f.
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-950a"), "alta historica sin recibo")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "SIN_RECIBO" in out
    assert "VEREDICTO GLOBAL: FALLO" in out


def test_grandfather_cutoff_pre_cutoff_warns_with_flag(tmp_path: Path) -> None:
    """DoD b-i con_fix: commit pre-cutoff sin recibo + cutoff_sha -> WARN, exit 0.

    Con el flag --grandfather-cutoff-sha, las altas cuyo commit es ancestro
    del cutoff SHA se degradan a WARN_GRANDFATHERED y el veredicto global
    NO falla. El informe cita el censo 17/30 (57%).
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-951a"), "alta historica sin recibo")
    code, out = run_guard(repo, "--grandfather-cutoff-sha", "HEAD")
    assert code == 0, out
    assert "WARN_GRANDFATHERED" in out
    assert "VEREDICTO GLOBAL: RECIBO_COHERENTE" in out
    assert "17/30 (57%)" in out
    assert "grandfathered: 1 alta(s) pre-cutoff" in out


def test_grandfather_cutoff_post_cutoff_still_fails(tmp_path: Path) -> None:
    """No-relajacion: commit post-cutoff sin recibo -> sigue FALLO.

    Un commit que NO es ancestro del cutoff SHA (es decir, post-cutoff) sin
    recibo sigue fallando como SIN_RECIBO, incluso con el flag.
    """
    repo = init_repo(tmp_path)
    # Crear un commit que NO es ancestro de HEAD (es decir, post-cutoff
    # en el contexto de la prueba, donde HEAD es el cutoff).
    commit_alta(repo, row("WOT-2026-952a"), "alta historica sin recibo")
    # Ahora creamos otro commit que es post-cutoff (no ancestro de HEAD).
    (repo / BACKLOG_REL).write_text(
        (repo / BACKLOG_REL).read_text(encoding="utf-8") + row("WOT-2026-953a"),
        encoding="utf-8",
    )
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "post-cutoff alta sin recibo")
    head = git(repo, "rev-parse", "HEAD").strip()
    # El cutoff es el commit anterior (HEAD^), asi que HEAD es post-cutoff.
    code, out = run_guard(repo, "--grandfather-cutoff-sha", f"{head}^")
    assert code == 1, out
    assert "SIN_RECIBO" in out
    assert "WOT-2026-953a" in out
    assert "VEREDICTO GLOBAL: FALLO" in out


def test_grandfather_cutoff_default_unchanged(tmp_path: Path) -> None:
    """Default intacto: sin flag, comportamiento identico al actual.

    El guard sin --grandfather-cutoff-sha debe comportarse exactamente igual
    que antes: altas sin recibo -> FALLO, con recibo -> COHERENTE.
    """
    repo = init_repo(tmp_path)
    # Alta sin recibo -> fallo
    commit_alta(repo, row("WOT-2026-960a"), "alta sin recibo")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "SIN_RECIBO" in out

    # Alta con recibo -> coherente
    repo2 = init_repo(tmp_path / "coherente")
    surface = backlog_surface(repo2)
    recibo = build_recibo(repo2, "WOT-2026-961a", row("WOT-2026-961a"), [surface])
    commit_alta(repo2, row("WOT-2026-961a"), msg_with_recibo("alta con recibo", recibo))
    code2, out2 = run_guard(repo2)
    assert code2 == 0, out2
    assert "RECIBO_COHERENTE" in out2


def test_grandfather_cutoff_mutation_verify(tmp_path: Path) -> None:
    """MUTACION: sin_fix/con_fix en el mismo repositorio.

    sin_fix: guard sin cutoff sobre el rango historico -> exit != 0 (rojo)
    con_fix: guard con cutoff sobre el mismo rango -> exit 0 (verde)
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-970a"), "alta historica sin recibo")
    # sin_fix: sin flag -> rojo
    code_red, out_red = run_guard(repo)
    assert code_red == 1, out_red
    assert "SIN_RECIBO" in out_red
    # con_fix: con flag -> verde
    code_green, out_green = run_guard(repo, "--grandfather-cutoff-sha", "HEAD")
    assert code_green == 0, out_green
    assert "WARN_GRANDFATHERED" in out_green
    assert "VEREDICTO GLOBAL: RECIBO_COHERENTE" in out_green


def test_closeout_default_cutoff_grandfathers_known_debt(
    tmp_path: Path, monkeypatch
) -> None:
    """_audit_closeout(cutoff_sha=None) usa GRANDFATHER_CUTOFF_SHA_DEFAULT.

    DoD: el camino real de --session-close (prepush_check --closeout-mode ->
    _audit_closeout sin cutoff_sha explicito) NUNCA paso el flag hasta este
    fix, asi que CUALQUIER cierre de sesion posterior a la deuda historica de
    6d341ff quedaba bloqueado por 56 altas que nadie pudo revisar
    retroactivamente. El SHA real del motor no existe en este repo sintetico,
    asi que el default se monkeypatchea al commit del repo de PRUEBA -- lo
    que se ejercita es el CABLEADO (cutoff_sha=None -> usa la constante),
    no el valor concreto del SHA (eso ya lo cubren D2/mutation-verify).
    """
    repo = init_repo(tmp_path)
    cutoff = commit_alta(repo, row("WOT-2026-980a"), "alta historica sin recibo")
    # Alta POST-cutoff, sigue exigiendo recibo real (el default no amnistia
    # nada nuevo).
    commit_alta(repo, row("WOT-2026-980b"), "alta reciente sin recibo")
    monkeypatch.setattr(cba, "GRANDFATHER_CUTOFF_SHA_DEFAULT", cutoff)

    code, lines, skipped, _findings = cba._audit_closeout(repo, cutoff_sha=None)
    out = "\n".join(lines)
    assert not skipped, out
    assert code == 1, out
    assert "WOT-2026-980a" in out and "WARN_GRANDFATHERED" in out
    assert "WOT-2026-980b" in out and "SIN_RECIBO" in out


def test_closeout_cutoff_empty_string_disables_grandfather(tmp_path: Path) -> None:
    """cutoff_sha='' (string vacio explicito) desactiva el grandfather.

    Distingue None (usa el default) de '' (opt-out explicito para quien
    quiera auditar sin amnistia).
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-981a"), "alta sin recibo")
    code, lines, skipped, _findings = cba._audit_closeout(repo, cutoff_sha="")
    out = "\n".join(lines)
    assert not skipped, out
    assert code == 1, out
    assert "SIN_RECIBO" in out
    assert "WARN_GRANDFATHERED" not in out


def test_closeout_extra_recibos_resolves_sin_recibo(tmp_path: Path) -> None:
    """_audit_closeout(extra_recibos=...) resuelve SIN_RECIBO (WOT-2026-089q).

    DoD: antes de este fix, el UNICO llamante real de produccion
    (`run_backlog_admission_check` en prepush_check.py) invocaba
    `_audit_closeout(project_root)` sin forma de inyectar un recibo generado
    FUERA del mensaje del commit -- asi que `--recibo-file` (ya documentado
    en el CLI) era alcanzable por invocacion manual pero INALCANZABLE desde
    `--session-close` real (medido dos veces: sesion 2026-09-26 y 2026-10-02,
    mismo hallazgo exacto). Mutation-verify: SIN `extra_recibos`, la alta
    sigue SIN_RECIBO (no hay regresion de comportamiento); CON el recibo
    correcto via `extra_recibos`, pasa a RECIBO_COHERENTE.
    """
    repo = init_repo(tmp_path)
    row_text = row("WOT-2026-982a")
    corpus = [
        backlog_surface(repo),
        {"path": ARCHIVE_REL, "tipo": "archive", "repo": "alta", "entradas": 0},
    ]
    recibo = build_recibo(repo, "WOT-2026-982a", row_text, corpus)
    sha = commit_alta(repo, row_text, "alta con recibo externo")

    # sin_fix: sin extra_recibos, sigue fallando igual que antes del cambio.
    code_sin, lines_sin, skipped_sin, _f = cba._audit_closeout(repo, extra_recibos=None)
    out_sin = "\n".join(lines_sin)
    assert not skipped_sin, out_sin
    assert code_sin == 1, out_sin
    assert "SIN_RECIBO" in out_sin

    # con_fix: con el recibo correcto inyectado, la misma alta pasa.
    code_con, lines_con, skipped_con, _f2 = cba._audit_closeout(
        repo, extra_recibos=[recibo]
    )
    out_con = "\n".join(lines_con)
    assert not skipped_con, out_con
    assert code_con == 0, out_con
    assert "RECIBO_COHERENTE" in out_con
    assert "SIN_RECIBO" not in out_con
    assert sha  # el commit auditado es el que recibio el recibo externo


def test_run_backlog_admission_check_reads_recibo_files_env(
    tmp_path: Path, monkeypatch
) -> None:
    """run_backlog_admission_check lee BACKLOG_ADMISSION_RECIBO_FILES (WOT-2026-089q).

    DoD: el call-site real de produccion (prepush_check.py) debe poder
    consumir recibos externos via variable de entorno, retrocompatible
    (variable vacia/ausente = comportamiento identico al anterior al fix).
    """
    repo = init_repo(tmp_path)
    row_text = row("WOT-2026-983a")
    corpus = [
        backlog_surface(repo),
        {"path": ARCHIVE_REL, "tipo": "archive", "repo": "alta", "entradas": 0},
    ]
    recibo = build_recibo(repo, "WOT-2026-983a", row_text, corpus)
    commit_alta(repo, row_text, "alta con recibo externo via env")

    recibo_path = tmp_path / "recibo_983a.json"
    recibo_path.write_text(json.dumps(recibo, ensure_ascii=False), encoding="utf-8")

    # sin_fix: sin la variable, sigue bloqueando (no-regresion).
    monkeypatch.delenv("BACKLOG_ADMISSION_RECIBO_FILES", raising=False)
    result_sin = run_backlog_admission_check(repo)
    assert result_sin.passed is False, result_sin.output
    assert "SIN_RECIBO" in result_sin.output

    # con_fix: con la variable apuntando al recibo externo, pasa.
    monkeypatch.setenv("BACKLOG_ADMISSION_RECIBO_FILES", str(recibo_path))
    result_con = run_backlog_admission_check(repo)
    assert result_con.passed is True, result_con.output
    assert "RECIBO_COHERENTE" in result_con.output


def test_run_backlog_admission_check_recibo_file_missing_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    """Un fichero de BACKLOG_ADMISSION_RECIBO_FILES inexistente falla CERRADO.

    DoD (hallazgo de revision por bucle adversarial, Codex/BA05): la carga de
    `_load_recibo_file` debe vivir DENTRO del `try` fail-closed de
    `run_backlog_admission_check`, nunca antes -- un fichero inexistente o
    con JSON invalido debe producir CheckResult(passed=False), no una
    excepcion sin capturar que tumbe el pipeline de cierre entero.
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-984a"), "alta sin recibo")

    monkeypatch.setenv(
        "BACKLOG_ADMISSION_RECIBO_FILES", str(tmp_path / "no_existe.json")
    )
    result = run_backlog_admission_check(repo)
    assert result.passed is False, result.output
    assert "medicion fallida" in result.output or "SIN_RECIBO" in result.output


def test_run_backlog_admission_check_recibo_file_invalid_json_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    """Un fichero de recibo con JSON invalido falla CERRADO, no crashea."""
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-985a"), "alta sin recibo")

    bad_path = tmp_path / "recibo_roto.json"
    bad_path.write_text("{esto no es json valido", encoding="utf-8")
    monkeypatch.setenv("BACKLOG_ADMISSION_RECIBO_FILES", str(bad_path))

    result = run_backlog_admission_check(repo)
    assert result.passed is False, result.output
    assert "medicion fallida" in result.output


def test_audit_closeout_call_without_extra_recibos_kwarg_unchanged(
    tmp_path: Path,
) -> None:
    """Llamada POSICIONAL/sin kwarg nuevo se comporta EXACTAMENTE igual que
    antes del fix (hallazgo de revision, tokenharbor_qwen/BA90): no basta con
    probar `extra_recibos=None` explicito -- un llamante que invoque
    `_audit_closeout(repo)` o `_audit_closeout(repo, cutoff_sha)` (como ya
    hacian el resto de tests de este fichero, sin tocar el parametro nuevo
    en absoluto) debe seguir dando el MISMO resultado que antes del cambio.
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-986a"), "alta sin recibo, sin extra_recibos")

    # Firma vieja exacta: solo repo, sin mencionar extra_recibos.
    _code, lines, skipped, _f = cba._audit_closeout(repo)
    out = "\n".join(lines)
    assert not skipped, out
    assert "SIN_RECIBO" in out or "WARN_GRANDFATHERED" in out

    # Firma vieja con cutoff_sha posicional, tampoco toca extra_recibos.
    code2, lines2, skipped2, _f2 = cba._audit_closeout(repo, "")
    out2 = "\n".join(lines2)
    assert not skipped2, out2
    assert code2 == 1, out2
    assert "SIN_RECIBO" in out2


def test_run_backlog_admission_check_empty_env_var_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    """BACKLOG_ADMISSION_RECIBO_FILES="" (vacia, no ausente) no cambia nada.

    Distingue "variable ausente" (delenv) de "variable presente pero vacia"
    (setenv con string vacio) -- ambas deben degradar a extra_recibos=None.
    """
    repo = init_repo(tmp_path)
    commit_alta(repo, row("WOT-2026-987a"), "alta sin recibo")

    monkeypatch.setenv("BACKLOG_ADMISSION_RECIBO_FILES", "")
    result = run_backlog_admission_check(repo)
    assert result.passed is False, result.output
    assert "SIN_RECIBO" in result.output


# Seccion WOT-2026-090s: todo consumidor real expone la via del recibo externo.


def _alta_con_recibo_externo(tmp_path: Path, cid: str) -> tuple[Path, Path]:
    """Repo con una alta SIN recibo en el mensaje y su recibo coherente en disco."""
    repo = init_repo(tmp_path)
    row_text = row(cid)
    corpus = [
        backlog_surface(repo),
        {"path": ARCHIVE_REL, "tipo": "archive", "repo": "alta", "entradas": 0},
    ]
    recibo = build_recibo(repo, cid, row_text, corpus)
    commit_alta(repo, row_text, "alta con recibo externo")
    recibo_path = tmp_path / f"recibo_{cid}.json"
    recibo_path.write_text(json.dumps(recibo, ensure_ascii=False), encoding="utf-8")
    return repo, recibo_path


def _consumir_cli_modo_directo(
    repo: Path, recibo: Path | None, _mp
) -> tuple[bool, str]:
    base = git(repo, "merge-base", "origin/main", "HEAD").strip()
    head = git(repo, "rev-parse", "HEAD").strip()
    extra = ["--recibo-file", str(recibo)] if recibo else []
    code, out = run_guard(repo, "--base", base, "--head", head, *extra)
    return code == 0, out


def _consumir_cli_modo_cierre(repo: Path, recibo: Path | None, _mp) -> tuple[bool, str]:
    extra = ["--recibo-file", str(recibo)] if recibo else []
    code, out = run_guard(repo, *extra)
    return code == 0, out


def _consumir_prepush_check(repo: Path, recibo: Path | None, mp) -> tuple[bool, str]:
    if recibo:
        mp.setenv("BACKLOG_ADMISSION_RECIBO_FILES", str(recibo))
    else:
        mp.delenv("BACKLOG_ADMISSION_RECIBO_FILES", raising=False)
    result = run_backlog_admission_check(repo)
    return result.passed, result.output


# Consumidores reales del guard en el motor. El cuarto, el hook pre-push que
# instala cada destino (`scripts/check_backlog_admission_hook.py`), vive en el
# repo del destino y se prueba alli: el motor no conoce sus hooks. El quinto,
# `--session-close`, llega a `prepush_check` por un subproceso: lo cubre
# test_session_close_entrega_la_via_de_recibo_a_prepush_check. La lista se
# contrasta con los call-sites reales en
# test_todo_call_site_de_audit_closeout_pasa_extra_recibos.
CONSUMIDORES = {
    "cli_modo_directo": _consumir_cli_modo_directo,
    "cli_modo_cierre": _consumir_cli_modo_cierre,
    "prepush_check": _consumir_prepush_check,
}


@pytest.mark.parametrize("consumidor", sorted(CONSUMIDORES))
def test_consumidores_exponen_la_via_de_recibo_externo(
    tmp_path: Path, monkeypatch, consumidor: str
) -> None:
    """WOT-2026-090s (b): cada consumidor real acepta el recibo externo.

    El CLI documenta `--recibo-file`, pero en modo cierre (sin --base/--head,
    que es como lo invoca el hook pre-push del destino) lo DESCARTABA en
    silencio. Medido 2026-10-06 en el destino real: 15 recibos coherentes ->
    15 SIN_RECIBO sin rango y RECIBO_COHERENTE con rango. Cada caso exige las
    dos mitades: sin recibo el consumidor bloquea (no es un verde vacuo) y con
    recibo pasa. Mutation-verify: quitar `extra_recibos` de la rama de cierre
    de `main()` pone rojo el caso `cli_modo_cierre`.
    """
    # Hermetico: la variable exportada en el shell no debe colarse en la
    # mitad "sin recibo" de ningun consumidor.
    monkeypatch.delenv("BACKLOG_ADMISSION_RECIBO_FILES", raising=False)
    repo, recibo = _alta_con_recibo_externo(tmp_path, "WOT-2026-990a")
    consumir = CONSUMIDORES[consumidor]

    ok_sin, out_sin = consumir(repo, None, monkeypatch)
    assert not ok_sin, out_sin
    assert "SIN_RECIBO" in out_sin

    ok_con, out_con = consumir(repo, recibo, monkeypatch)
    assert ok_con, out_con
    assert "RECIBO_COHERENTE" in out_con
    assert "SIN_RECIBO" not in out_con


def test_session_close_entrega_la_via_de_recibo_a_prepush_check(
    tmp_path: Path, monkeypatch
) -> None:
    """WOT-2026-090s (b): el paso real del cierre entrega la variable.

    `--session-close` ejecuta `session_closeout._step_prepush_check`, que lanza
    prepush_check.py como SUBPROCESO (gates.step_prepush_check -> _run_script
    -> closeout_steps.support.run_script). La via del recibo externo
    (`BACKLOG_ADMISSION_RECIBO_FILES`) solo llega si esa cadena hereda el
    entorno. Con un project_root temporal sin link de motor, el runner resuelve
    `<root>/scripts/prepush_check.py`: aqui, una sonda que sale con 0 solo si
    recibe la variable. Dos mitades: sin variable el paso da FAIL; con ella,
    PASS. Mutation-verify: un `env` que no parta de `os.environ` en el runner
    pone roja la mitad PASS.
    """
    from scripts.session_closeout import _step_prepush_check

    sonda = tmp_path / "scripts" / "prepush_check.py"
    sonda.parent.mkdir(parents=True)
    sonda.write_text(
        "import os\n"
        "import sys\n"
        "valor = os.environ.get('BACKLOG_ADMISSION_RECIBO_FILES')\n"
        "sys.exit(0 if valor == 'a.json;b.json' else 1)\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("BACKLOG_ADMISSION_RECIBO_FILES", raising=False)
    sin = _step_prepush_check(tmp_path, dry_run=False)
    assert sin.status == "FAIL", sin.detail

    monkeypatch.setenv("BACKLOG_ADMISSION_RECIBO_FILES", "a.json;b.json")
    con = _step_prepush_check(tmp_path, dry_run=False)
    assert con.status == "PASS", con.detail


def test_cli_modo_cierre_no_relaja_la_coherencia(tmp_path: Path) -> None:
    """WOT-2026-090s (a): reenviar el recibo NO relaja su contraste.

    El recibo externo pasa ahora tambien por la rama de cierre del CLI; debe
    contrastarse igual que en modo directo. Un recibo con N mentiroso llega
    por --recibo-file y el guard sigue en ROJO con RECIBO_INCOHERENTE.
    """
    repo = init_repo(tmp_path)
    row_text = row("WOT-2026-991a")
    corpus = [
        backlog_surface(repo),
        {"path": ARCHIVE_REL, "tipo": "archive", "repo": "alta", "entradas": 0},
    ]
    recibo = build_recibo(repo, "WOT-2026-991a", row_text, corpus)
    recibo["corpus"][0]["entradas"] += 1
    recibo["entradas_censadas"] += 1
    commit_alta(repo, row_text, "alta con recibo externo incoherente")
    recibo_file = tmp_path / "recibo_incoherente.json"
    recibo_file.write_text(json.dumps(recibo, ensure_ascii=False), encoding="utf-8")

    code, out = run_guard(repo, "--recibo-file", str(recibo_file))

    assert code == 1, out
    assert "RECIBO_INCOHERENTE" in out
    assert "VEREDICTO GLOBAL: RECIBO_COHERENTE" not in out


def _call_sites_de_audit_closeout(scripts_dir: Path) -> list[tuple[str, bool]]:
    """(fichero:linea, pasa extra_recibos) de cada llamada real en scripts/."""
    sites: list[tuple[str, bool]] = []
    for py in sorted(scripts_dir.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", None)
            )
            if name == "_audit_closeout":
                where = f"{py.relative_to(scripts_dir.parent).as_posix()}:{node.lineno}"
                sites.append(
                    (where, any(kw.arg == "extra_recibos" for kw in node.keywords))
                )
    return sites


def test_todo_call_site_de_audit_closeout_pasa_extra_recibos() -> None:
    """WOT-2026-090s (b): enumera MECANICAMENTE los consumidores del guard.

    Familia `obs-grandfather-cutoff-flag-exists-but-consumer-never-passes-it`,
    cuarta instancia: la via existe y un consumidor no la pasa (09-24 el
    cutoff, 09-26 y 10-02 los recibos en el cierre, 10-06 la rama de cierre
    del CLI). Una lista escrita a mano no ve al consumidor nuevo; este test
    recorre con `ast` todas las llamadas a `_audit_closeout` de scripts/ y
    exige `extra_recibos=` en cada una. Sobre la revision anterior al fix
    habria nombrado `scripts/check_backlog_admission.py` (la rama de cierre de
    `main()`). El minimo de 2 llamadas evita un verde vacuo si la funcion se
    renombra.
    """
    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    sites = _call_sites_de_audit_closeout(scripts_dir)

    assert len(sites) >= 2, sites
    sin_via = [where for where, pasa in sites if not pasa]
    assert not sin_via, f"llamadas a _audit_closeout sin extra_recibos: {sin_via}"


# Seccion WOT-2026-127b: unicidad del id de alta ENTRE las refs del repo.
# Repos git REALES en tmp_path, sin mocks de git (D8); solo los fallos de
# medicion se simulan, para fijar el fail-open.


def _alta_en_rama(
    repo: Path, rama: str, cid: str, titulo: str, desde: str = "main"
) -> str:
    """Crea `rama` desde `desde` y da de alta `cid` con recibo coherente."""
    git(repo, "checkout", "-b", rama, desde)
    recibo = build_recibo(repo, cid, row(cid, titulo), [backlog_surface(repo)])
    return commit_alta(
        repo, row(cid, titulo), msg_with_recibo(f"alta {cid} {titulo}", recibo)
    )


def _vuelve_a_main(repo: Path) -> None:
    git(repo, "checkout", "main")


def test_127b_veredicto_nuevo_es_de_fallo() -> None:
    """ID_EN_OTRA_RAMA pertenece a los veredictos que hacen fallar al guard."""
    assert cba.VER_OTRA_RAMA == "ID_EN_OTRA_RAMA"
    assert cba.VER_OTRA_RAMA in cba.FAIL_VERDICTS


def test_127b_mismo_id_fila_distinta_en_otra_rama_local_falla(tmp_path: Path) -> None:
    """ROJO del Paso 0 (R1): dos sesiones dan de alta el MISMO id con filas
    distintas; la primera ya es ref local visible cuando llega la segunda."""
    repo = init_repo(tmp_path)
    tip = _alta_en_rama(repo, "memoria-opus", "WOT-2026-126a", "lectura tolerante")
    _vuelve_a_main(repo)
    _alta_en_rama(repo, "nocturno", "WOT-2026-126a", "proceso huerfano")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "VEREDICTO: ID_EN_OTRA_RAMA" in out
    assert "refs/heads/memoria-opus" in out
    assert f"tip {tip[:12]}" in out
    assert "colisiones 1" in out
    assert "NO tiene override" in out  # la salida del falso positivo se explica
    assert "VEREDICTO GLOBAL: FALLO" in out


def test_127b_mismo_id_fila_distinta_en_ref_remota_falla(tmp_path: Path) -> None:
    """R2: la hermana solo existe como `refs/remotes/origin/otra`."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "otra", "WOT-2026-126a", "fila de la otra sesion")
    git(repo, "push", "origin", "otra")
    _vuelve_a_main(repo)
    git(repo, "branch", "-D", "otra")
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "mi fila distinta")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "refs/remotes/origin/otra" in out
    assert "ID_EN_OTRA_RAMA" in out


def test_127b_la_otra_ref_lo_tiene_en_el_archive_falla(tmp_path: Path) -> None:
    """El barrido cubre las DOS superficies: cola viva y archive."""
    repo = init_repo(tmp_path)
    git(repo, "checkout", "-b", "cerrada")
    archive = repo / ARCHIVE_REL
    archive.write_text(
        archive.read_text(encoding="utf-8") + row("WOT-2026-126a", "ya cerrada"),
        encoding="utf-8",
    )
    git(repo, "add", ARCHIVE_REL)
    git(repo, "commit", "-m", "cierra 126a")
    _vuelve_a_main(repo)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "alta nueva del mismo id")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "refs/heads/cerrada" in out
    assert "ID_EN_OTRA_RAMA" in out


def test_127b_colision_sin_recibo_tambien_se_nombra(tmp_path: Path) -> None:
    """La colision no depende del recibo: una alta SIN_RECIBO tambien la lleva."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "memoria-opus", "WOT-2026-126a", "primera")
    _vuelve_a_main(repo)
    git(repo, "checkout", "-b", "nocturno")
    commit_alta(repo, row("WOT-2026-126a", "segunda"), "alta sin recibo")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "VEREDICTO: SIN_RECIBO" in out
    assert "VEREDICTO: ID_EN_OTRA_RAMA" in out


def test_127b_rama_que_contiene_la_alta_no_es_colision(tmp_path: Path) -> None:
    """(a) La MISMA alta vista por una rama que la contiene (descendiente)."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "mi alta")
    git(repo, "checkout", "-b", "hermana")
    (repo / "README.md").write_text("# otro\n", encoding="utf-8")
    git(repo, "commit", "-am", "trabajo posterior de la hermana")
    git(repo, "checkout", "mia")
    code, out = run_guard(repo)
    assert code == 0, out
    assert "ID_EN_OTRA_RAMA" not in out
    assert "pares (tip,id) con fila en otras refs 1" in out
    assert "colisiones 0" in out


def test_127b_fila_editada_en_rama_que_contiene_la_alta_no_es_colision(
    tmp_path: Path,
) -> None:
    """(a) La hermana descendiente cambio el ESTADO de la fila despues: sigue
    siendo la misma alta (el commit del alta es ancestro de su tip)."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "mi alta")
    git(repo, "checkout", "-b", "hermana")
    p = repo / BACKLOG_REL
    p.write_text(
        p.read_text(encoding="utf-8").replace("| pending |", "| done |"),
        encoding="utf-8",
    )
    git(repo, "commit", "-am", "cierra 126a")
    git(repo, "checkout", "mia")
    code, out = run_guard(repo)
    assert code == 0, out
    assert "pares (tip,id) con fila en otras refs 1" in out
    assert "colisiones 0" in out


def test_127b_misma_fila_cherry_pick_en_otra_rama_no_es_colision(
    tmp_path: Path,
) -> None:
    """(a) Alta cherry-picked: otro SHA, fila identica -> misma alta."""
    repo = init_repo(tmp_path)
    sha = _alta_en_rama(repo, "mia", "WOT-2026-126a", "mi alta")
    git(repo, "checkout", "-b", "copia", "main")
    (repo / "README.md").write_text("# otro\n", encoding="utf-8")
    git(repo, "commit", "-am", "base distinta: el cherry-pick no repite el SHA")
    git(repo, "cherry-pick", sha)
    git(repo, "checkout", "mia")
    code, out = run_guard(repo)
    assert code == 0, out
    assert "pares (tip,id) con fila en otras refs 1" in out
    assert "colisiones 0" in out


def test_127b_rama_propia_amendada_y_republicada_no_es_colision(
    tmp_path: Path,
) -> None:
    """(a) `origin/<mi-rama>` conserva la fila VIEJA de MI alta tras un amend:
    es la rama propia, no otra."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "titulo viejo")
    git(repo, "push", "origin", "mia")
    git(repo, "reset", "--hard", "main")
    recibo = build_recibo(
        repo,
        "WOT-2026-126a",
        row("WOT-2026-126a", "titulo nuevo"),
        [backlog_surface(repo)],
    )
    commit_alta(
        repo,
        row("WOT-2026-126a", "titulo nuevo"),
        msg_with_recibo("alta amendada", recibo),
    )
    code, out = run_guard(repo)
    assert code == 0, out
    assert "ID_EN_OTRA_RAMA" not in out


def test_127b_mismo_espejo_con_otro_nombre_de_rama_si_es_colision(
    tmp_path: Path,
) -> None:
    """Control de la exclusion de rama propia: es por NOMBRE de rama. La misma
    historia en una rama con otro nombre ve `origin/mia` como ajena."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "titulo viejo")
    git(repo, "push", "origin", "mia")
    _vuelve_a_main(repo)
    _alta_en_rama(repo, "otra-sesion", "WOT-2026-126a", "titulo nuevo")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "refs/remotes/origin/mia" in out


def test_127b_id_solo_mencionado_en_prosa_de_otra_ref_no_es_colision(
    tmp_path: Path,
) -> None:
    """(d) Forma de fila, no id suelto: una mencion en la celda Titulo de OTRA
    ficha de otra rama no es una alta de ese id."""
    repo = init_repo(tmp_path)
    git(repo, "checkout", "-b", "prosa")
    commit_alta(
        repo,
        row("WOT-2026-777z", "se decidio no dar de alta WOT-2026-126a"),
        "menciona 126a en prosa",
    )
    _vuelve_a_main(repo)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "mi alta")
    code, out = run_guard(repo)
    assert code == 0, out
    assert "pares (tip,id) con fila en otras refs 0" in out


def test_127b_sin_refs_hermanas_utiles_pasa(tmp_path: Path) -> None:
    """Fail-open: solo `main` como ref ajena y sin el id -> alta valida pasa."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "mi alta")
    code, out = run_guard(repo)
    assert code == 0, out
    assert "refs barridas 2 (tips distintos 1" in out  # main y origin/main
    assert "colisiones 0" in out


def test_127b_repo_sin_ninguna_ref_hermana_declara_el_aviso(tmp_path: Path) -> None:
    """Denominador 0: aviso explicito y rc 0 (ni verde mudo ni bloqueo)."""
    repo = init_repo(tmp_path)
    recibo = build_recibo(
        repo, "WOT-2026-126a", row("WOT-2026-126a"), [backlog_surface(repo)]
    )
    commit_alta(repo, row("WOT-2026-126a"), msg_with_recibo("alta en main", recibo))
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    code, out = run_guard(repo, "--base", "HEAD~1", "--head", "HEAD")
    assert code == 0, out
    assert "refs barridas 0" in out
    assert "AVISO: sin refs hermanas que contrastar" in out


@pytest.mark.parametrize("fallo", ["for-each-ref", "cat-file"])
def test_127b_fallo_de_medicion_de_refs_es_fail_open_con_aviso(
    tmp_path: Path, monkeypatch, fallo: str
) -> None:
    """Un git roto al leer refs NO bloquea ni da rc 2: avisa y sigue."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "memoria-opus", "WOT-2026-126a", "primera")
    _vuelve_a_main(repo)
    _alta_en_rama(repo, "nocturno", "WOT-2026-126a", "segunda")
    base = git(repo, "merge-base", "origin/main", "HEAD").strip()
    head = git(repo, "rev-parse", "HEAD").strip()
    real_git, real_batch = cba.git, cba._git_batch

    def git_roto(r: Path, *args: str) -> str:
        if fallo == "for-each-ref" and "for-each-ref" in args:
            raise cba.MeasurementError("for-each-ref simulado roto")
        return real_git(r, *args)

    def batch_roto(r: Path, args: list[str], stdin: bytes) -> bytes:
        if fallo == "cat-file":
            raise cba.MeasurementError("cat-file simulado roto")
        return real_batch(r, args, stdin)

    monkeypatch.setattr(cba, "git", git_roto)
    monkeypatch.setattr(cba, "_git_batch", batch_roto)
    code, lines, findings = cba.audit_range(
        repo, base, head, [BACKLOG_REL, ARCHIVE_REL]
    )
    out = "\n".join(lines)
    assert code == 0, out
    assert "NO verificada" in out
    assert "simulado roto" in out
    assert all(f["veredicto"] != "ID_EN_OTRA_RAMA" for f in findings)


def test_127b_timeout_de_barrido_de_refs_es_medicion_fallida(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un timeout Git no puede degradarse al fail-open ordinario de 127b."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-232o"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    commit_alta_with_ficha(
        repo,
        candidate,
        msg_with_recibo("alta con timeout de refs", receipt),
        ticket,
        FICHA_CARRIL_CONFORME,
    )
    real_git = cba.git

    def git_timeout(r: Path, *args: str) -> str:
        if "for-each-ref" in args:
            raise cba.GitTimeoutError("git for-each-ref excedio el timeout")
        return real_git(r, *args)

    monkeypatch.setattr(cba, "git", git_timeout)

    rc = cba.main(["--git-root", str(repo), "--base", cutoff, "--head", "HEAD"])

    assert rc == 2
    output = capsys.readouterr().out
    assert "MEDICION_FALLIDA" in output
    assert "SKIP" not in output


def test_127b_json_publica_veredicto_ref_y_commit(tmp_path: Path) -> None:
    """--json: el hallazgo nombra veredicto, ref y commit; el denominador va
    en `lines`."""
    repo = init_repo(tmp_path)
    tip = _alta_en_rama(repo, "memoria-opus", "WOT-2026-126a", "primera")
    _vuelve_a_main(repo)
    _alta_en_rama(repo, "nocturno", "WOT-2026-126a", "segunda")
    code, out = run_guard(repo, "--json")
    assert code == 1, out
    report = json.loads(out)
    hallazgo = next(
        f for f in report["findings"] if f["veredicto"] == "ID_EN_OTRA_RAMA"
    )
    assert hallazgo["candidato_id"] == "WOT-2026-126a"
    motivos = " ".join(hallazgo["motivos"])
    assert "refs/heads/memoria-opus" in motivos
    assert tip[:12] in motivos
    assert any(ln.startswith("unicidad de id entre refs:") for ln in report["lines"])


def test_127b_la_concurrencia_real_intra_rama_sigue_marcandose(tmp_path: Path) -> None:
    """Control: el fix NO afloja ALTA_CONCURRENTE (reintroduccion de un id ya
    anadido con recibo por una alta anterior del rango), sin tocar refs."""
    repo = init_repo(tmp_path)
    git(repo, "checkout", "-b", "mia")
    surface = backlog_surface(repo)
    recibo1 = build_recibo(repo, "WOT-2026-923a", row("WOT-2026-923a"), [dict(surface)])
    commit_alta(repo, row("WOT-2026-923a"), msg_with_recibo("alta 923a", recibo1))
    (repo / BACKLOG_REL).write_text(HEADER, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "retira 923a")
    recibo2 = build_recibo(repo, "WOT-2026-923a", row("WOT-2026-923a"), [surface])
    commit_alta(repo, row("WOT-2026-923a"), msg_with_recibo("re-alta 923a", recibo2))
    code, out = run_guard(repo)
    assert code == 1, out
    assert "VEREDICTO: ALTA_CONCURRENTE" in out
    assert "ID_EN_OTRA_RAMA" not in out


def test_127b_ticket_previo_que_cambia_de_superficie_no_es_colision(
    tmp_path: Path,
) -> None:
    """Medido en el workspace real (WOT-2026-068s, rango de 150 commits): una
    rama vieja conserva la fila ABIERTA de un ticket que mi rama movio al
    archive. El id ya existia en el ancestro comun: es el mismo ticket, no una
    colision entre dos altas."""
    repo = init_repo(tmp_path, backlog_extra=row("WOT-2026-068s", "abierta"))
    git(repo, "checkout", "-b", "vieja", "main")
    (repo / "README.md").write_text("# otro\n", encoding="utf-8")
    git(repo, "commit", "-am", "trabajo de la rama vieja")
    git(repo, "checkout", "-b", "mia", "main")
    (repo / BACKLOG_REL).write_text(HEADER, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "saca 068s de la cola viva")
    recibo = build_recibo(
        repo,
        "WOT-2026-068s",
        row("WOT-2026-068s", "cerrada"),
        [backlog_surface(repo)],
    )
    archive = repo / ARCHIVE_REL
    archive.write_text(
        archive.read_text(encoding="utf-8") + row("WOT-2026-068s", "cerrada"),
        encoding="utf-8",
    )
    git(repo, "add", ARCHIVE_REL)
    git(repo, "commit", "-m", msg_with_recibo("068s al archive", recibo))
    _code, out = run_guard(repo)
    assert "pares (tip,id) con fila en otras refs 2" in out  # main y la rama vieja
    assert "colisiones 0" in out
    assert "ID_EN_OTRA_RAMA" not in out


def test_127b_fila_identica_en_backlog_no_exime_otra_distinta_en_el_archive(
    tmp_path: Path,
) -> None:
    """Ronda 2 (F-A): una misma ref con la fila IDENTICA en backlog y otra
    DISTINTA del mismo id en el archive sigue siendo una colision; la igualdad
    de UNA fila no puede eximir al tip entero."""
    repo = init_repo(tmp_path)
    _alta_en_rama(repo, "mia", "WOT-2026-126a", "mi alta")
    git(repo, "checkout", "-b", "hermana", "main")
    commit_alta(repo, row("WOT-2026-126a", "mi alta"), "copia identica en backlog")
    archive = repo / ARCHIVE_REL
    archive.write_text(
        archive.read_text(encoding="utf-8") + row("WOT-2026-126a", "otra distinta"),
        encoding="utf-8",
    )
    git(repo, "add", ARCHIVE_REL)
    git(repo, "commit", "-m", "fila distinta del mismo id en el archive")
    git(repo, "checkout", "mia")
    code, out = run_guard(repo)
    assert code == 1, out
    assert "VEREDICTO: ID_EN_OTRA_RAMA" in out
    assert "refs/heads/hermana" in out
    assert "(filas distintas leidas 2)" in out  # la identica y la distinta


# Seccion exencion retroactiva 6p: lista cerrada.

_TR_FICHA_SIN_LENTES = "redactada_por: TR\ntriador_modelo: kilo|nan/gemma4\n"

_WOT_2026_262A_EXEMPTIONS = (
    ("WOT-2026-017d", "91f75505ad31", cba.LENTES_TR_NO_CONFORME),
    ("WOT-2026-109f", "060b4ded923c", cba.LENTES_TR_NO_CONFORME),
    ("WOT-2026-088x", "9c0162d835c2", cba.LENTES_TR_NO_CONFORME),
    ("WOT-2026-088y", "1b2f6c39d2f6", cba.LENTES_TR_NO_CONFORME),
)

_WOT_2026_397A_6P_EXEMPTION = (
    "WOT-2026-369b",
    "585234b6ff33",
    cba.LENTES_TR_NO_CONFORME,
)

_WOT_2026_397B_6P_EXEMPTIONS = (
    ("WOT-2026-146j", "6c99d97b3875", cba.VER_SIN_RECIBO),
    ("WOT-2026-146j", "6c99d97b3875", cba.LENTES_TR_NO_CONFORME),
    ("WOT-2026-276d", "9d54e3654ee3", cba.LENTES_TR_NO_CONFORME),
)

_WOT_2026_576_6P_EXEMPTIONS = (
    ("WOT-2026-546", "7b3ed8ee4e98", cba.VER_INCOHERENTE),
    ("WOT-2026-548", "6de142121acf", cba.VER_CONCURRENTE),
    ("WOT-2026-550", "9da9fd1dfd86", cba.VER_CONCURRENTE),
    ("WOT-2026-552", "380b1207ad8c", cba.VER_CONCURRENTE),
    ("WOT-2026-553", "ec30ac436995", cba.VER_CONCURRENTE),
    ("WOT-2026-554", "76e32954e043", cba.VER_CONCURRENTE),
    ("WOT-2026-547", "84d03313ae47", cba.VER_CONCURRENTE),
    ("WOT-2026-549", "aa53a0e2da86", cba.VER_CONCURRENTE),
    ("WOT-2026-480b", "785dd15524e9", cba.VER_CONCURRENTE),
    ("WOT-2026-556", "46c7c1c0fd21", cba.VER_CONCURRENTE),
    ("WOT-2026-566", "256a0f7d2516", cba.VER_CONCURRENTE),
    ("WOT-2026-229j", "72b75b2c100c", cba.VER_CONCURRENTE),
    ("WOT-2026-087", "ddb597f420e5", cba.VER_CONCURRENTE),
    ("WOT-2026-229k", "4e54e250d297", cba.VER_CONCURRENTE),
    ("WOT-2026-229l", "bbaf1b978ffb", cba.VER_CONCURRENTE),
)

_WOT_2026_576_PRIMARY_CASES = (
    ("WOT-2026-568", "7f5cf7017fbb"),
    ("WOT-2026-568b", "31da3555cf70"),
    ("WOT-2026-569", "3e0049890ced"),
)


def _exempt(monkeypatch, *tuples: tuple[str, str, str]) -> None:
    monkeypatch.setattr(cba, "ADMISSION_6P_RETROACTIVE_EXEMPT", frozenset(tuples))


def _alta_tr_sin_recibo(tmp_path: Path, monkeypatch, ticket: str) -> tuple[Path, str]:
    """Alta TR sin recibo post-corte: produce SIN_RECIBO y LENTES_TR_NO_CONFORME."""
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    sha = commit_alta_with_ficha(
        repo, row(ticket), "alta TR sin recibo", ticket, _TR_FICHA_SIN_LENTES
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    return repo, sha[:12]


def _verdicts(findings: list[dict], ticket: str) -> set[str]:
    return {f["veredicto"] for f in findings if f.get("candidato_id") == ticket}


@pytest.mark.parametrize("candidate_id, sha12, verdict", _WOT_2026_262A_EXEMPTIONS)
def test_6p_262a_exact_tuple_degrades_to_warn(candidate_id, sha12, verdict):
    """Cada tupla exacta de 262a degrada c-14 a WARN retroactivo."""
    finding = {
        "candidato_id": candidate_id,
        "commit": f"{sha12}deadbeef",
        "veredicto": verdict,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 1
    assert finding["veredicto"] == cba.VER_ADMISSION_WARN_RETROACTIVE
    assert finding["veredicto_original"] == verdict
    assert lines == [
        f"ALTA {candidate_id} en {sha12} -> VEREDICTO: "
        "ADMISSION_6P_WARN_RETROACTIVE: LENTES_TR_NO_CONFORME; "
        "exencion retroactiva DEC bd521da6 (WOT-2026-262a)"
    ]


def test_6p_262a_same_id_other_sha_still_fails():
    """El mismo id con otro sha no casa la exencion cerrada y sigue fallando."""
    candidate_id, _sha12, verdict = _WOT_2026_262A_EXEMPTIONS[0]
    finding = {
        "candidato_id": candidate_id,
        "commit": "0" * 12,
        "veredicto": verdict,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 0
    assert finding["veredicto"] == cba.LENTES_TR_NO_CONFORME
    assert finding["veredicto"] in cba.FAIL_VERDICTS
    assert "veredicto_original" not in finding
    assert lines == []


def test_6p_392a_exact_tuple_degrades_to_warn():
    """La tupla exacta de 392a degrada ID_EN_OTRA_RAMA a WARN retroactivo."""
    finding = {
        "candidato_id": "WOT-2026-127i",
        "commit": "ff49ab446381deadbeef",
        "veredicto": cba.VER_OTRA_RAMA,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 1
    assert finding["veredicto"] == cba.VER_ADMISSION_WARN_RETROACTIVE
    assert finding["veredicto_original"] == cba.VER_OTRA_RAMA
    assert lines == [
        "ALTA WOT-2026-127i en ff49ab446381 -> VEREDICTO: "
        "ADMISSION_6P_WARN_RETROACTIVE: ID_EN_OTRA_RAMA; "
        "exencion retroactiva DEC e867021f (WOT-2026-392a)"
    ]


def test_6p_392a_same_id_other_sha_or_verdict_still_fails():
    """La exencion de 392a no casa si cambia el sha o el veredicto."""
    findings = [
        {
            "candidato_id": "WOT-2026-127i",
            "commit": "0" * 12,
            "veredicto": cba.VER_OTRA_RAMA,
            "motivos": [],
        },
        {
            "candidato_id": "WOT-2026-127i",
            "commit": "ff49ab446381deadbeef",
            "veredicto": cba.VER_SIN_RECIBO,
            "motivos": [],
        },
    ]
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption(findings, lines) == 0
    assert [finding["veredicto"] for finding in findings] == [
        cba.VER_OTRA_RAMA,
        cba.VER_SIN_RECIBO,
    ]
    assert all("veredicto_original" not in finding for finding in findings)
    assert lines == []


def test_6p_392a_sibling_candidate_same_sha_still_fails():
    """La exencion de 392a no se propaga al candidato hermano 127j."""
    finding = {
        "candidato_id": "WOT-2026-127j",
        "commit": "ff49ab446381deadbeef",
        "veredicto": cba.VER_OTRA_RAMA,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 0
    assert finding["veredicto"] == cba.VER_OTRA_RAMA
    assert "veredicto_original" not in finding
    assert lines == []


def test_6p_397a_exact_tuple_degrades_to_warn():
    """La tupla exacta de 369b degrada c-14 a WARN retroactivo."""
    candidate_id, sha12, verdict = _WOT_2026_397A_6P_EXEMPTION
    finding = {
        "candidato_id": candidate_id,
        "commit": f"{sha12}deadbeef",
        "veredicto": verdict,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 1
    assert finding["veredicto"] == cba.VER_ADMISSION_WARN_RETROACTIVE
    assert finding["veredicto_original"] == verdict
    assert lines == [
        "ALTA WOT-2026-369b en 585234b6ff33 -> VEREDICTO: "
        "ADMISSION_6P_WARN_RETROACTIVE: LENTES_TR_NO_CONFORME; "
        "exencion retroactiva DEC 9556aa2d (WOT-2026-397a)"
    ]


def test_6p_397a_same_id_other_sha_or_verdict_still_fails():
    """La exencion de 369b no casa si cambia el sha o el veredicto."""
    candidate_id, sha12, verdict = _WOT_2026_397A_6P_EXEMPTION
    findings = [
        {
            "candidato_id": candidate_id,
            "commit": "0" * 12,
            "veredicto": verdict,
            "motivos": [],
        },
        {
            "candidato_id": candidate_id,
            "commit": f"{sha12}deadbeef",
            "veredicto": cba.VER_SIN_RECIBO,
            "motivos": [],
        },
    ]
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption(findings, lines) == 0
    assert [finding["veredicto"] for finding in findings] == [
        cba.LENTES_TR_NO_CONFORME,
        cba.VER_SIN_RECIBO,
    ]
    assert all("veredicto_original" not in finding for finding in findings)
    assert lines == []


def test_6p_397a_sibling_candidate_same_sha_still_fails():
    """La exencion de 369b no se propaga a otro candidato con el mismo sha."""
    _candidate_id, sha12, verdict = _WOT_2026_397A_6P_EXEMPTION
    finding = {
        "candidato_id": "WOT-2026-369c",
        "commit": f"{sha12}deadbeef",
        "veredicto": verdict,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 0
    assert finding["veredicto"] == verdict
    assert "veredicto_original" not in finding
    assert lines == []


@pytest.mark.parametrize("candidate_id, sha12, verdict", _WOT_2026_397B_6P_EXEMPTIONS)
def test_6p_397b_exact_tuples_degrade_to_warn(candidate_id, sha12, verdict):
    """Las tres tuplas nominales de 397b degradan c-14 a WARN retroactivo."""
    finding = {
        "candidato_id": candidate_id,
        "commit": f"{sha12}deadbeef",
        "veredicto": verdict,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 1
    assert finding["veredicto"] == cba.VER_ADMISSION_WARN_RETROACTIVE
    assert finding["veredicto_original"] == verdict
    assert "DEC e3d47c4b (WOT-2026-397b)" in lines[0]


def test_6p_397b_same_id_other_sha_or_verdict_still_fails():
    """Las tuplas de 397b solo casan con sha y veredicto exactos."""
    findings = [
        {
            "candidato_id": "WOT-2026-146j",
            "commit": "0" * 12,
            "veredicto": cba.VER_SIN_RECIBO,
            "motivos": [],
        },
        {
            "candidato_id": "WOT-2026-276d",
            "commit": "9d54e3654ee3deadbeef",
            "veredicto": cba.VER_SIN_RECIBO,
            "motivos": [],
        },
    ]
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption(findings, lines) == 0
    assert [finding["veredicto"] for finding in findings] == [
        cba.VER_SIN_RECIBO,
        cba.VER_SIN_RECIBO,
    ]
    assert all("veredicto_original" not in finding for finding in findings)
    assert lines == []


@pytest.mark.parametrize("candidate_id, sha12, verdict", _WOT_2026_576_6P_EXEMPTIONS)
def test_6p_576_exact_tuples_degrade_to_warn(candidate_id, sha12, verdict):
    """Before: cada finding representa una tupla DEC 576 exacta.
    During: se aplica la exencion nominal de admision.
    After: degrada a WARN y conserva el veredicto original y la etiqueta.
    """
    finding = {
        "candidato_id": candidate_id,
        "commit": f"{sha12}deadbeef",
        "veredicto": verdict,
        "motivos": [],
    }
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption([finding], lines) == 1
    assert finding["veredicto"] == cba.VER_ADMISSION_WARN_RETROACTIVE
    assert finding["veredicto_original"] == verdict
    assert "DEC 2794a96d (WOT-2026-576)" in lines[0]


def test_6p_576_mutants_fail_closed():
    """Before: se construyen mutantes de SHA, veredicto e id nuevo.
    During: se ejecuta la coincidencia cerrada de las ternas.
    After: ninguno se degrada y todos conservan un veredicto fallido.
    """
    candidate_id, sha12, verdict = _WOT_2026_576_6P_EXEMPTIONS[1]
    findings = [
        {
            "candidato_id": candidate_id,
            "commit": "0" * 12,
            "veredicto": verdict,
            "motivos": [],
        },
        {
            "candidato_id": candidate_id,
            "commit": f"{sha12}deadbeef",
            "veredicto": cba.VER_INCOHERENTE,
            "motivos": [],
        },
        {
            "candidato_id": "WOT-2026-999z",
            "commit": f"{sha12}deadbeef",
            "veredicto": verdict,
            "motivos": [],
        },
    ]
    lines: list[str] = []

    assert cba._apply_admission_6p_exemption(findings, lines) == 0
    assert [finding["veredicto"] for finding in findings] == [
        verdict,
        cba.VER_INCOHERENTE,
        verdict,
    ]
    assert all(finding["veredicto"] in cba.FAIL_VERDICTS for finding in findings)
    assert lines == []


@pytest.mark.parametrize("ticket, historical_sha12", _WOT_2026_576_PRIMARY_CASES)
def test_primary_source_576_exact_commits_degrade_to_warn(
    monkeypatch, tmp_path, ticket, historical_sha12
):
    """Before: la alta sintetica usa un ticket y un commit de DEC 576.
    During: se autoriza solo el SHA generado para probar PRIMARY_SOURCE_CHECK.
    After: el hallazgo exacto degrada a WARN con la etiqueta nueva.
    """
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    commit = commit_alta_with_ficha(
        repo, row(ticket), "alta retroactiva", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, commit)
    lines: list[str] = []

    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": commit}, lines)

    assert finding is not None
    assert commit[:12] != historical_sha12
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    assert "DEC 2794a96d (WOT-2026-576)" in lines[-1]


def test_primary_source_576_mutants_fail_closed(monkeypatch, tmp_path):
    """Before: una alta exenta recibe un segundo commit y una alta nueva.
    During: se consulta PRIMARY_SOURCE_CHECK con la tabla cerrada.
    After: ambos casos conservan PRIMARY_SOURCE_CHECK_NO_CONFORME.
    """
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-568"
    first_commit = commit_alta_with_ficha(
        repo, row(ticket), "alta historica sintetica", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, first_commit)
    second_commit = commit_alta_with_ficha(
        repo, row(ticket), "realta del mismo id", ticket, _primary_trigger_ficha()
    )
    different = cba._primary_source_finding(
        repo, {"id": ticket, "commit": second_commit}, []
    )
    new_ticket = "WOT-2026-999z"
    new_commit = commit_alta_with_ficha(
        repo, row(new_ticket), "alta no exenta", new_ticket, _primary_trigger_ficha()
    )
    new_finding = cba._primary_source_finding(
        repo, {"id": new_ticket, "commit": new_commit}, []
    )

    assert different is not None
    assert different["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
    assert new_finding is not None
    assert new_finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME


@pytest.mark.parametrize(
    "candidate_id",
    [
        *(
            candidate_id
            for candidate_id, _sha12, _verdict in _WOT_2026_576_6P_EXEMPTIONS
        ),
        *(ticket for ticket, _sha12 in _WOT_2026_576_PRIMARY_CASES),
    ],
)
def test_576_exemption_dec_returns_new_label_for_all_18_ids(candidate_id):
    """Before: candidate_id pertenece a las 18 altas de DEC 576.
    During: se resuelve su DEC mediante la rama nominal.
    After: todos devuelven exactamente la etiqueta de WOT-2026-576.
    """
    assert cba._exemption_dec(candidate_id) == "DEC 2794a96d (WOT-2026-576)"


def test_576_source_contains_message_id_and_closed_list_declaration():
    """Before: se lee el fuente versionado del guard.
    During: se comprueban los literales de trazabilidad de la DEC 576.
    After: el messageId y la declaracion de lista cerrada estan presentes.
    """
    source = (
        Path(__file__).resolve().parents[2] / "scripts" / "check_backlog_admission.py"
    ).read_text(encoding="utf-8")

    assert "2794a96d-769c-474e-ac6e-28c390639e0c" in source
    assert "Lista cerrada: nunca por fecha ni corte" in source


_DEC_104W_LABEL = "DEC e032642c-37f6-4d7c-873b-247010c50aa6 (WOT-2026-397c)"


@pytest.mark.parametrize(
    "commit, expected",
    [
        ("380d42e044f0" + "a" * 28, cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE),
        ("380d42e044f1" + "a" * 28, cba.VER_PRIMARY_SOURCE_NO_CONFORME),
        ("0" * 40, cba.VER_PRIMARY_SOURCE_NO_CONFORME),
    ],
)
def test_primary_source_104w_canonical_table_only_exempts_its_alta_commit(
    monkeypatch, tmp_path, commit, expected
):
    """Before: una ficha de 104w sin recibo valido y la tabla canonica intacta.
    During: se simula solo la lectura de git, para usar el SHA12 versionado.
    After: solo 380d42e044f0 degrada a WARN; otro commit sigue en NO_CONFORME.
    """
    monkeypatch.setattr(
        cba,
        "_is_ancestor",
        lambda _repo, ancestor, _commit: ancestor == cba.PRIMARY_SOURCE_CUTOFF_SHA,
    )
    monkeypatch.setattr(
        cba, "rev_content", lambda *_args: _primary_trigger_ficha().encode("utf-8")
    )
    lines: list[str] = []

    finding = cba._primary_source_finding(
        tmp_path, {"id": "WOT-2026-104w", "commit": commit}, lines
    )

    assert finding is not None
    assert finding["veredicto"] == expected
    assert (_DEC_104W_LABEL in lines[-1]) is (
        expected == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    )


def test_primary_source_104w_real_repo_label_and_mutants_fail_closed(
    monkeypatch, tmp_path
):
    """Before: 104w tiene un alta autorizada, una realta y hay un id no exento.
    During: se consulta PRIMARY_SOURCE_CHECK sobre commits reales de git.
    After: el alta autorizada cita la DEC nueva; los otros dos casos y el
        veredicto global siguen fallando.
    """
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-104w"
    first_commit = commit_alta_with_ficha(
        repo, row(ticket), "alta historica sintetica", ticket, _primary_trigger_ficha()
    )
    _allow_synthetic_primary_source_commit(monkeypatch, ticket, first_commit)
    lines: list[str] = []
    exact = cba._primary_source_finding(
        repo, {"id": ticket, "commit": first_commit}, lines
    )
    second_commit = commit_alta_with_ficha(
        repo, row(ticket), "realta del mismo id", ticket, _primary_trigger_ficha()
    )
    different = cba._primary_source_finding(
        repo, {"id": ticket, "commit": second_commit}, []
    )
    new_ticket = "WOT-2026-999z"
    new_commit = commit_alta_with_ficha(
        repo, row(new_ticket), "alta no exenta", new_ticket, _primary_trigger_ficha()
    )
    new_finding = cba._primary_source_finding(
        repo, {"id": new_ticket, "commit": new_commit}, []
    )
    code, _lines, _findings = cba._apply_lens_and_primary_checks(
        repo,
        second_commit,
        [{"id": ticket, "commit": second_commit}],
        ["VEREDICTO GLOBAL: RECIBO_COHERENTE"],
        [],
        0,
    )

    assert exact is not None
    assert exact["veredicto"] == cba.VER_PRIMARY_SOURCE_WARN_RETROACTIVE
    assert _DEC_104W_LABEL in lines[-1]
    assert "DEC ee81f56e" not in lines[-1]
    assert different is not None
    assert different["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
    assert new_finding is not None
    assert new_finding["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
    assert code == 1


def test_dec_104w_is_a_closed_traceable_primary_source_subset():
    """Before: la DEC de 104w ampara una sola alta.
    During: se leen su subconjunto y el fuente versionado del guard.
    After: la lista es cerrada, disjunta de las otras DEC y cita su messageId.
    """
    source = (
        Path(__file__).resolve().parents[2] / "scripts" / "check_backlog_admission.py"
    ).read_text(encoding="utf-8")

    assert frozenset({"WOT-2026-104w"}) == cba.PRIMARY_SOURCE_EXEMPT_DEC_104W
    assert cba.PRIMARY_SOURCE_EXEMPT_DEC_104W <= cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT
    assert cba.PRIMARY_SOURCE_EXEMPT_DEC_104W.isdisjoint(
        cba.PRIMARY_SOURCE_EXEMPT_DEC_E0F1A909
        | cba.PRIMARY_SOURCE_EXEMPT_DEC_9556AA2D
        | cba.PRIMARY_SOURCE_EXEMPT_DEC_E3D47C4B
        | cba.PRIMARY_SOURCE_EXEMPT_DEC_2794A96D
    )
    assert "# DEC 2026-12-24, messageId e032642c-37f6-4d7c-873b-247010c50aa6" in source


@pytest.mark.parametrize(
    "candidate_id, expected",
    [
        *(
            (candidate_id, "DEC bd521da6 (WOT-2026-262a)")
            for candidate_id, _sha12, _verdict in _WOT_2026_262A_EXEMPTIONS
        ),
        ("WOT-2026-088p", "DEC 5be64f90 (WOT-2026-231r)"),
        ("WOT-2026-141b", "DEC 5be64f90 (WOT-2026-231r)"),
        ("WOT-2026-232b", "DEC 5ed73b6a (WOT-2026-161c)"),
        ("WOT-2026-127i", "DEC e867021f (WOT-2026-392a)"),
        ("WOT-2026-369b", "DEC 9556aa2d (WOT-2026-397a)"),
        ("WOT-2026-146j", "DEC e3d47c4b (WOT-2026-397b)"),
        ("WOT-2026-276d", "DEC e3d47c4b (WOT-2026-397b)"),
    ],
)
def test_6p_exemption_dec_preserves_named_decisions(candidate_id, expected):
    """262a cita su DEC; 231r y 161c conservan sus DEC."""
    assert cba._exemption_dec(candidate_id) == expected


def test_6p_exempt_tuple_exact_match_degrades_and_global_passes(tmp_path, monkeypatch):
    """(a) SIN_RECIBO + LENTES_TR_NO_CONFORME exactos -> WARN; global y rc verdes."""
    ticket = "WOT-2026-161v"
    repo, sha12 = _alta_tr_sin_recibo(tmp_path, monkeypatch, ticket)
    code_before, _lines, _skipped, findings_before = cba._audit_closeout(
        repo, cutoff_sha=""
    )
    assert code_before == 1
    assert _verdicts(findings_before, ticket) >= {
        cba.VER_SIN_RECIBO,
        cba.LENTES_TR_NO_CONFORME,
    }
    _exempt(
        monkeypatch,
        (ticket, sha12, cba.VER_SIN_RECIBO),
        (ticket, sha12, cba.LENTES_TR_NO_CONFORME),
    )
    code, lines, skipped, findings = cba._audit_closeout(repo, cutoff_sha="")
    assert code == 0 and not skipped
    assert _verdicts(findings, ticket) == {cba.VER_ADMISSION_WARN_RETROACTIVE}
    assert all(f["veredicto"] not in cba.FAIL_VERDICTS for f in findings)
    degraded = [f for f in findings if f.get("veredicto_original")]
    assert {f["veredicto_original"] for f in degraded} == {
        cba.VER_SIN_RECIBO,
        cba.LENTES_TR_NO_CONFORME,
    }
    expected = (
        f"ALTA {ticket} en {sha12} -> VEREDICTO: ADMISSION_6P_WARN_RETROACTIVE: "
        "SIN_RECIBO; exencion retroactiva DEC 5ed73b6a (WOT-2026-161c)"
    )
    assert expected in lines
    globals_ = [line for line in lines if line.startswith("VEREDICTO GLOBAL")]
    assert globals_ == ["VEREDICTO GLOBAL: RECIBO_COHERENTE"]


def test_6p_exempt_alta_concurrente_exact_match_degrades(tmp_path, monkeypatch):
    """(a) ALTA_CONCURRENTE exacta (reintroduccion con recibo) -> WARN, rc 0."""
    repo = init_repo(tmp_path)
    ticket = "WOT-2026-923a"
    surface = backlog_surface(repo)
    recibo1 = build_recibo(repo, ticket, row(ticket), [dict(surface)])
    commit_alta(repo, row(ticket), msg_with_recibo("alta", recibo1))
    (repo / BACKLOG_REL).write_text(HEADER, encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "retira")
    recibo2 = build_recibo(repo, ticket, row(ticket), [surface])
    sha12 = commit_alta(repo, row(ticket), msg_with_recibo("re-alta", recibo2))[:12]
    code_before, _l, _s, findings_before = cba._audit_closeout(repo, cutoff_sha="")
    assert code_before == 1
    assert cba.VER_CONCURRENTE in _verdicts(findings_before, ticket)
    _exempt(monkeypatch, (ticket, sha12, cba.VER_CONCURRENTE))
    code, lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha="")
    assert code == 0, lines
    assert cba.VER_ADMISSION_WARN_RETROACTIVE in _verdicts(findings, ticket)
    assert cba.VER_CONCURRENTE not in _verdicts(findings, ticket)


def test_6p_exempt_same_id_other_commit_still_fails(tmp_path, monkeypatch):
    """(b) mismo id y veredicto pero OTRO commit: no se degrada, sigue rc 1."""
    ticket = "WOT-2026-161v"
    repo, sha12 = _alta_tr_sin_recibo(tmp_path, monkeypatch, ticket)
    other = "0" * 12
    assert other != sha12
    _exempt(
        monkeypatch,
        (ticket, other, cba.VER_SIN_RECIBO),
        (ticket, other, cba.LENTES_TR_NO_CONFORME),
    )
    code, lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha="")
    assert code == 1
    assert _verdicts(findings, ticket) >= {
        cba.VER_SIN_RECIBO,
        cba.LENTES_TR_NO_CONFORME,
    }
    assert not any(f.get("veredicto_original") for f in findings)
    assert not any("ADMISSION_6P_WARN_RETROACTIVE" in line for line in lines)


def test_6p_exempt_other_verdict_same_id_and_commit_not_degraded(tmp_path, monkeypatch):
    """(c) exentar SOLO SIN_RECIBO deja LENTES_TR_NO_CONFORME del mismo id/commit
    fallando; y una tupla con veredicto que no es el medido no degrada nada."""
    ticket = "WOT-2026-161v"
    repo, sha12 = _alta_tr_sin_recibo(tmp_path, monkeypatch, ticket)
    _exempt(monkeypatch, (ticket, sha12, cba.VER_SIN_RECIBO))
    code, _lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha="")
    assert code == 1
    assert _verdicts(findings, ticket) == {
        cba.VER_ADMISSION_WARN_RETROACTIVE,
        cba.LENTES_TR_NO_CONFORME,
    }
    _exempt(monkeypatch, (ticket, sha12, cba.VER_INCOHERENTE))
    code2, _lines2, _skipped2, findings2 = cba._audit_closeout(repo, cutoff_sha="")
    assert code2 == 1
    assert cba.VER_ADMISSION_WARN_RETROACTIVE not in _verdicts(findings2, ticket)
    assert cba.VER_SIN_RECIBO in _verdicts(findings2, ticket)


def test_6p_exempt_list_contract_is_the_closed_19():
    """(d) la lista es cerrada: 38 tuplas bien formadas y sin comodines."""
    exempt = cba.ADMISSION_6P_RETROACTIVE_EXEMPT
    assert len(exempt) == 38
    for candidate_id, sha12, verdict in exempt:
        if candidate_id is None:
            assert (sha12, verdict) == ("2ef767a50dcb", cba.VER_INCOHERENTE)
        else:
            assert cba.ID_RE.fullmatch(candidate_id)
        assert re.fullmatch(r"[0-9a-f]{12}", sha12)
        assert verdict in cba.FAIL_VERDICTS
    assert cba.VER_ADMISSION_WARN_RETROACTIVE not in cba.FAIL_VERDICTS
    assert sum(1 for entry in exempt if entry[0] is None) == 1
    assert ("WOT-2026-231e", "2ef767a50dcb", "SIN_RECIBO") in exempt
    assert ("WOT-2026-127i", "ff49ab446381", cba.VER_OTRA_RAMA) in exempt
    # WOT-2026-231r: solo el commit de alta exacto de 141b, y solo c-14.
    assert [entry for entry in exempt if entry[0] == "WOT-2026-141b"] == [
        ("WOT-2026-141b", "b54bf8cb23db", "LENTES_TR_NO_CONFORME")
    ]
    assert all(entry[0] != "WOT-2026-088p" for entry in exempt)
    assert set(_WOT_2026_262A_EXEMPTIONS) <= exempt
    assert _WOT_2026_397A_6P_EXEMPTION in exempt
    assert set(_WOT_2026_397B_6P_EXEMPTIONS) <= exempt
    assert {
        ("WOT-2026-546", "7b3ed8ee4e98", cba.VER_INCOHERENTE),
        ("WOT-2026-548", "6de142121acf", cba.VER_CONCURRENTE),
        ("WOT-2026-550", "9da9fd1dfd86", cba.VER_CONCURRENTE),
        ("WOT-2026-552", "380b1207ad8c", cba.VER_CONCURRENTE),
        ("WOT-2026-553", "ec30ac436995", cba.VER_CONCURRENTE),
        ("WOT-2026-554", "76e32954e043", cba.VER_CONCURRENTE),
        ("WOT-2026-547", "84d03313ae47", cba.VER_CONCURRENTE),
        ("WOT-2026-549", "aa53a0e2da86", cba.VER_CONCURRENTE),
        ("WOT-2026-480b", "785dd15524e9", cba.VER_CONCURRENTE),
        ("WOT-2026-556", "46c7c1c0fd21", cba.VER_CONCURRENTE),
        ("WOT-2026-566", "256a0f7d2516", cba.VER_CONCURRENTE),
        ("WOT-2026-229j", "72b75b2c100c", cba.VER_CONCURRENTE),
        ("WOT-2026-087", "ddb597f420e5", cba.VER_CONCURRENTE),
        ("WOT-2026-229k", "4e54e250d297", cba.VER_CONCURRENTE),
        ("WOT-2026-229l", "bbaf1b978ffb", cba.VER_CONCURRENTE),
    } <= exempt
    assert frozenset({"WOT-2026-568", "WOT-2026-568b", "WOT-2026-569"}) == (
        cba.PRIMARY_SOURCE_EXEMPT_DEC_2794A96D
    )


def test_6p_new_alta_without_receipt_not_in_list_still_fails(tmp_path):
    """(e) un alta nueva sin recibo que no esta en la lista: SIN_RECIBO y rc 1,
    con la lista real (sin monkeypatch)."""
    ticket = "WOT-2026-961z"
    assert all(entry[0] != ticket for entry in cba.ADMISSION_6P_RETROACTIVE_EXEMPT)
    repo = init_repo(tmp_path)
    commit_alta(repo, row(ticket), "alta nueva sin recibo")
    code, out = run_guard(repo)
    assert code == 1, out
    assert f"{ticket}" in out and "VEREDICTO: SIN_RECIBO" in out
    assert "ADMISSION_6P_WARN_RETROACTIVE" not in out


def _archive_row(ticket: str, state: str = "completed", reactivation: str = "-") -> str:
    """Build an eight-column archived queue row for contract fixtures."""
    return (
        f"| Media | {ticket} | archived deliverable_type: code | s | {state} | "
        f"- | test | {reactivation} |\n"
    )


def _archive_surface(repo: Path) -> dict:
    """Describe the archive surface using the production recount helper."""
    n = cba._recount_surface(repo, {"path": ARCHIVE_REL, "tipo": "archive"}, None, repo)
    return {"path": ARCHIVE_REL, "tipo": "archive", "repo": "alta", "entradas": n}


def _commit_archive_alta(repo: Path, row_text: str, ticket: str) -> str:
    """Append an archived row with the admission receipt required by the guard."""
    receipt = build_recibo(repo, ticket, row_text, [_archive_surface(repo)])
    archive = repo / ARCHIVE_REL
    archive.write_text(archive.read_text(encoding="utf-8") + row_text, encoding="utf-8")
    git(repo, "add", ARCHIVE_REL)
    git(repo, "commit", "-m", msg_with_recibo("archive alta", receipt))
    return git(repo, "rev-parse", "HEAD").strip()


def _commit_backlog_bytes(
    repo: Path, content: bytes, ticket: str, row_text: str
) -> str:
    """Commit raw backlog bytes while keeping the admission receipt coherent."""
    receipt = build_recibo(repo, ticket, row_text, [backlog_surface(repo)])
    (repo / BACKLOG_REL).write_bytes(content)
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", msg_with_recibo("backlog alta", receipt))
    return git(repo, "rev-parse", "HEAD").strip()


def test_m01_contract_delta_rejects_backlog_row_outside_table(tmp_path: Path) -> None:
    """m-01: a newly appended row outside Vista rapida is a new violation."""
    repo = init_repo(tmp_path / "outside", backlog_extra="\ntexto fuera de tabla\n")
    base = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-901a"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    head = commit_alta(repo, candidate, msg_with_recibo("alta fuera", receipt))
    code, output = run_guard(repo, "--base", base, "--head", head)
    assert code == 1, output
    assert ticket in output
    assert "contrato cola viva" in output
    assert "BASE=0" in output and "HEAD=1" in output and "nuevas=1" in output

    good = init_repo(tmp_path / "inside")
    good_base = git(good, "rev-parse", "HEAD").strip()
    good_ticket = "WOT-2026-901b"
    good_row = row(good_ticket)
    good_receipt = build_recibo(good, good_ticket, good_row, [backlog_surface(good)])
    good_head = commit_alta(
        good, good_row, msg_with_recibo("alta dentro", good_receipt)
    )
    good_code, good_output = run_guard(good, "--base", good_base, "--head", good_head)
    assert good_code == 0, good_output


def test_m02_contract_delta_rejects_completed_archive_without_landing_evidence(
    tmp_path: Path,
) -> None:
    """m-02: completed archive rows need landing evidence."""
    repo = init_repo(tmp_path / "missing", archive_extra="# base archive\n")
    base = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-902a"
    head = _commit_archive_alta(repo, _archive_row(ticket), ticket)
    code, output = run_guard(repo, "--base", base, "--head", head)
    assert code == 1, output
    assert ticket in output and "landing evidence" in output
    assert "nuevas=1" in output

    good = init_repo(tmp_path / "landed", archive_extra="# base archive\n")
    good_base = git(good, "rev-parse", "HEAD").strip()
    good_ticket = "WOT-2026-902b"
    good_head = _commit_archive_alta(
        good, _archive_row(good_ticket, reactivation="commit:abc123"), good_ticket
    )
    good_code, good_output = run_guard(good, "--base", good_base, "--head", good_head)
    assert good_code == 0, good_output


def test_m03_inherited_contract_violation_does_not_block_valid_admission(
    tmp_path: Path,
) -> None:
    """m-03: only the BASE-to-HEAD contract delta is blocking."""
    inherited = _archive_row("WOT-2026-903a")
    repo = init_repo(tmp_path / "inherited", archive_extra=inherited)
    base = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-903b"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    head = commit_alta(repo, candidate, msg_with_recibo("valid alta", receipt))
    code, output = run_guard(repo, "--base", base, "--head", head)
    assert code == 0, output
    assert "BASE=1" in output and "HEAD=1" in output and "nuevas=0" in output

    fresh = init_repo(tmp_path / "fresh")
    fresh_base = git(fresh, "rev-parse", "HEAD").strip()
    bad_ticket = "WOT-2026-903c"
    bad_head = _commit_archive_alta(fresh, _archive_row(bad_ticket), bad_ticket)
    bad_code, bad_output = run_guard(fresh, "--base", fresh_base, "--head", bad_head)
    assert bad_code == 1, bad_output


def test_m04_contract_rules_are_not_copied_into_admission_guard() -> None:
    """m-04: the admission guard delegates rule ownership to the contract."""
    source = Path(cba.__file__).read_text(encoding="utf-8")
    assert "def validate_" not in source
    assert "_ticket_rows_outside_table" not in source
    assert "OUTSIDE the" not in source
    assert "Vista rapida" not in source


def test_m05_repeated_raw_newlines_in_head_are_a_contract_violation(
    tmp_path: Path,
) -> None:
    """m-05: raw CRCRLF expansion is measured from the committed blob."""
    repo = init_repo(tmp_path / "expanded")
    base = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-905a"
    candidate = row(ticket)
    content = (repo / BACKLOG_REL).read_bytes() + candidate.encode("utf-8")
    head = _commit_backlog_bytes(
        repo, content.replace(b"\n", b"\r\r\n"), ticket, candidate
    )
    code, output = run_guard(repo, "--base", base, "--head", head)
    assert code == 1, output

    good = init_repo(tmp_path / "intact")
    good_base = git(good, "rev-parse", "HEAD").strip()
    good_ticket = "WOT-2026-905b"
    good_row = row(good_ticket)
    good_receipt = build_recibo(good, good_ticket, good_row, [backlog_surface(good)])
    good_head = commit_alta(good, good_row, msg_with_recibo("intact", good_receipt))
    good_code, good_output = run_guard(good, "--base", good_base, "--head", good_head)
    assert good_code == 0, good_output


def test_m06_line_number_shift_of_inherited_violation_is_not_new(
    tmp_path: Path,
) -> None:
    """m-06: violation identity ignores the diagnostic line number."""
    inherited = "\ntexto fuera de tabla\n" + row("WOT-2026-906a")
    repo = init_repo(tmp_path / "shifted", backlog_extra=inherited)
    base = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-906b"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    backlog = repo / BACKLOG_REL
    original = backlog.read_text(encoding="utf-8")
    backlog.write_text(HEADER + candidate + original[len(HEADER) :], encoding="utf-8")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", msg_with_recibo("shift inherited", receipt))
    head = git(repo, "rev-parse", "HEAD").strip()
    code, output = run_guard(repo, "--base", base, "--head", head)
    assert code == 0, output
    assert "BASE=1" in output and "HEAD=1" in output and "nuevas=0" in output


@pytest.mark.parametrize("outside", [True, False])
def test_m07_closeout_and_cli_without_range_apply_contract_delta(
    tmp_path: Path, outside: bool
) -> None:
    """m-07: both production closeout entry points enforce the same delta."""
    extra = "\ntexto fuera de tabla\n" if outside else ""
    repo = init_repo(
        tmp_path / ("outside" if outside else "inside"), backlog_extra=extra
    )
    ticket = "WOT-2026-907a" if outside else "WOT-2026-907b"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    commit_alta(repo, candidate, msg_with_recibo("closeout alta", receipt))
    code_cli, output_cli = run_guard(repo)
    code_direct, lines_direct, skipped, _findings = cba._audit_closeout(
        repo, cutoff_sha=""
    )
    output_direct = "\n".join(lines_direct)
    expected = 1 if outside else 0
    assert code_cli == expected, output_cli
    assert code_direct == expected, output_direct
    assert not skipped
    if outside:
        assert ticket in output_cli and "VEREDICTO GLOBAL: FALLO" in output_cli
        assert ticket in output_direct and "VEREDICTO GLOBAL: FALLO" in output_direct


def test_m08_missing_ticket_prefix_fails_measurement_closed(
    tmp_path: Path, monkeypatch
) -> None:
    """m-08: no link and no environment fallback produce rc 2."""
    repo = init_repo(tmp_path / "missing-link")
    base = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-908a"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    head = commit_alta(repo, candidate, msg_with_recibo("missing prefix", receipt))
    (repo / ".agent" / "config" / "motor_destination_link.json").unlink()
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    code, output = run_guard(repo, "--base", base, "--head", head)
    assert code == 2
    assert "MEDICION_FALLIDA" in output and "ticket_prefix" in output

    good = init_repo(tmp_path / "with-link")
    good_base = git(good, "rev-parse", "HEAD").strip()
    good_ticket = "WOT-2026-908b"
    good_row = row(good_ticket)
    good_receipt = build_recibo(good, good_ticket, good_row, [backlog_surface(good)])
    good_head = commit_alta(
        good, good_row, msg_with_recibo("with prefix", good_receipt)
    )
    good_code, good_output = run_guard(good, "--base", good_base, "--head", good_head)
    assert good_code == 0, good_output


def test_m09_isolated_script_from_foreign_cwd_enforces_contract(
    tmp_path: Path,
) -> None:
    """m-09: ``python -I`` still reaches the motor imports and guard."""
    repo = init_repo(tmp_path / "isolated", backlog_extra="\ntexto fuera de tabla\n")
    ticket = "WOT-2026-909a"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    commit_alta(repo, candidate, msg_with_recibo("isolated alta", receipt))
    foreign_cwd = tmp_path / "foreign-cwd"
    foreign_cwd.mkdir()
    proc = subprocess.run(
        [sys.executable, "-I", str(GUARD), "--git-root", str(repo)],
        cwd=foreign_cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 1, output
    assert output.count("VIOLACION CONTRATO COLA VIVA") == 1
    assert ticket in output

    good = init_repo(tmp_path / "g")
    good_ticket = "WOT-2026-909b"
    good_row = row(good_ticket)
    good_receipt = build_recibo(good, good_ticket, good_row, [backlog_surface(good)])
    commit_alta(good, good_row, msg_with_recibo("isolated good", good_receipt))
    good_proc = subprocess.run(
        [sys.executable, "-I", str(GUARD), "--git-root", str(good)],
        cwd=foreign_cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    good_output = (good_proc.stdout or "") + (good_proc.stderr or "")
    assert good_proc.returncode == 0, good_output


def test_contract_delta_json_has_one_finding_per_new_violation(tmp_path: Path) -> None:
    """The JSON mode exposes each newly introduced contract violation."""
    repo = init_repo(tmp_path / "json", backlog_extra="\ntexto fuera de tabla\n")
    base = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-910a"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    head = commit_alta(repo, candidate, msg_with_recibo("json alta", receipt))
    code, output = run_guard(repo, "--base", base, "--head", head, "--json")
    report = json.loads(output)
    assert code == 1
    contract_findings = [
        finding
        for finding in report["findings"]
        if finding.get("veredicto") == "CONTRATO_COLA_VIVA_NUEVA"
    ]
    assert len(contract_findings) == 1
    assert ticket in contract_findings[0]["violacion"]


def test_contract_delta_names_skip_for_unrelated_or_custom_surfaces(
    tmp_path: Path,
) -> None:
    """The delta never turns a non-default surface into a silent green."""
    repo = init_repo(tmp_path / "skip")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "unrelated")
    head = git(repo, "rev-parse", "HEAD").strip()
    code, output = run_guard(repo, "--base", base, "--head", head)
    assert code == 0
    assert "SKIP" in output and "ninguna de las superficies" in output

    custom_code, custom_output = run_guard(
        repo,
        "--base",
        base,
        "--head",
        head,
        "--backlog-file",
        "custom-backlog.md",
    )
    assert custom_code == 0
    assert "SKIP" in custom_output and "superficies por defecto" in custom_output


def _stage_local_admission(
    repo: Path,
    ticket: str,
    message: str,
    *,
    with_ficha: bool = True,
    with_other_file: bool = False,
) -> Path:
    """Stage a commit-msg admission fixture without creating its commit."""
    candidate = row(ticket)
    backlog = repo / BACKLOG_REL
    backlog.write_text(
        backlog.read_text(encoding="utf-8") + candidate,
        encoding="utf-8",
        newline="\n",
    )
    paths = [BACKLOG_REL]
    if with_ficha:
        ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
        ficha.write_text("redactada_por: co\n", encoding="utf-8", newline="\n")
        paths.append(str(ficha.relative_to(repo)))
    if with_other_file:
        (repo / "README.md").write_text("changed\n", encoding="utf-8", newline="\n")
        paths.append("README.md")
    git(repo, "add", *paths)
    message_file = repo / "COMMIT_MSG"
    message_file.write_text(message, encoding="utf-8", newline="\n")
    return message_file


def _local_receipt_message(ticket: str) -> str:
    """Return the minimal malformed receipt used by local rejection tests."""
    payload = json.dumps({"candidato_id": ticket}, separators=(",", ":"))
    return f"alta local\n\nBACKLOG-ADMISSION-RECIBO: {payload}\n"


def _local_valid_receipt_message(repo: Path, ticket: str) -> str:
    """Return a field-complete receipt for a staged local-admission fixture."""
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    return msg_with_recibo("alta local valida", receipt)


def test_421a_a01_local_hook_does_not_run_historical_audit(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """a-01: staged admission validates receipt fields locally, without a sweep."""
    repo = init_repo(tmp_path / "a01")
    ticket = "WOT-2026-421a"
    message_file = _stage_local_admission(repo, ticket, _local_receipt_message(ticket))
    monkeypatch.setattr(
        cba,
        "audit_range",
        lambda *_args, **_kwargs: pytest.fail("the local hook must not sweep history"),
    )

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert "RECIBO_INCOHERENTE" in output
    assert "corpus_sha ausente" in output


def test_421a_a02_missing_message_receipt_is_sin_recibo(tmp_path: Path, capsys) -> None:
    """a-02: no matching candidate receipt rejects the staged admission."""
    repo = init_repo(tmp_path / "a02")
    ticket = "WOT-2026-421b"
    message_file = _stage_local_admission(repo, ticket, "alta sin recibo\n")

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert "SIN_RECIBO" in output
    assert "backlog_db_compare.py --emit-recibo" in output
    assert ticket in output


def test_421b_check_commit_local_sin_marcador_preserves_legacy_text(
    tmp_path: Path, capsys
) -> None:
    """El caso sin marcador conserva literalmente el diagnostico anterior.

    Before: el indice staged contiene una alta y el mensaje no tiene marcador.
    During: ``check_commit_local`` valida el mensaje del hook.
    After: devuelve rc 1, mantiene el texto antiguo y anade su causa.
    """
    repo = init_repo(tmp_path / "local-no-marker")
    ticket = "WOT-2026-421b"
    message_file = _stage_local_admission(repo, ticket, "alta sin recibo\n")

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert "falta BACKLOG-ADMISSION-RECIBO en el mensaje del commit" in output
    assert f"(causa={cba.CAUSA_SIN_MARCADOR})" in output
    assert "Genera el recibo con:" in output


def test_421b_check_commit_local_reports_json_no_parse_cause(
    tmp_path: Path, capsys
) -> None:
    """El hook local distingue un marcador cuyo JSON no parsea.

    Before: el indice staged contiene una alta y un marcador JSON roto.
    During: ``check_commit_local`` deriva la causa desde el mensaje.
    After: devuelve rc 1 con causa JSON_NO_PARSEA y el hint ejecutable.
    """
    repo = init_repo(tmp_path / "local-json-broken")
    ticket = "WOT-2026-421b"
    message_file = _stage_local_admission(
        repo,
        ticket,
        "alta JSON roto\n\nBACKLOG-ADMISSION-RECIBO: {esto no es json\n",
    )

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert f"causa={cba.CAUSA_JSON_NO_PARSEA}" in output
    assert "el recibo esta presente pero no parsea como JSON" in output
    assert "falta BACKLOG-ADMISSION-RECIBO en el mensaje del commit" not in output
    assert "backlog_db_compare.py --emit-recibo" in output
    assert "Genera el recibo con:" in output


def test_421b_check_commit_local_reports_foreign_candidate_cause(
    tmp_path: Path, capsys
) -> None:
    """El hook local identifica un recibo valido de otro candidato.

    Before: el indice staged contiene una alta y un marcador de otro id.
    During: ``check_commit_local`` deriva la causa sin consultar recibos externos.
    After: devuelve rc 1 con causa CANDIDATO_AJENO y conserva el hint.
    """
    repo = init_repo(tmp_path / "local-foreign")
    ticket = "WOT-2026-421b"
    foreign_id = "WOT-2026-888"
    message_file = _stage_local_admission(
        repo,
        ticket,
        "alta con recibo ajeno\n\n"
        f"BACKLOG-ADMISSION-RECIBO: {json.dumps({'candidato_id': foreign_id})}\n",
    )

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert f"causa={cba.CAUSA_CANDIDATO_AJENO}" in output
    assert f"el recibo declara otro candidato_id {foreign_id!r}" in output
    assert "falta BACKLOG-ADMISSION-RECIBO en el mensaje del commit" not in output
    assert "backlog_db_compare.py --emit-recibo" in output
    assert "Genera el recibo con:" in output


def test_421a_a02_receipt_hint_emits_a_valid_receipt_with_real_row_text(
    tmp_path: Path, capsys
) -> None:
    """The remediation command includes the real row and emits a valid receipt."""
    repo = init_repo(tmp_path / "a02-hint")
    ticket = "WOT-2026-421c"
    candidate = row(ticket)
    message_file = _stage_local_admission(repo, ticket, "alta sin recibo\n")
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8", newline="\n")
    git(repo, "add", str(ficha.relative_to(repo)))

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    hint = next(
        line
        for line in output.splitlines()
        if "backlog_db_compare.py --emit-recibo" in line
    )
    executable_hint, _note = hint[hint.index("python ") :].split(" (", maxsplit=1)
    assert "<" not in executable_hint
    assert ">" not in executable_hint
    assert "--veredicto NUEVA" in executable_hint
    assert "--row-text" in hint
    assert candidate.strip() in hint

    receipt_path = repo / "receipt.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "backlog_db_compare.py"),
            "--emit-recibo",
            "--candidato-id",
            ticket,
            "--row-text",
            candidate,
            "--veredicto",
            "NUEVA",
            "--ficha",
            f".agent/collaboration/FICHA_{ticket}.md",
            "--git-root",
            str(repo),
            "--out",
            str(receipt_path),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    emitted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert cba._check_recibo_fields(emitted) == []


def test_421a_a03_unrelated_staged_commit_skips_before_message_or_ficha_io(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """a-03: a staged non-backlog commit pays no local admission cost."""
    repo = init_repo(tmp_path / "a03")
    (repo / "README.md").write_text("unrelated\n", encoding="utf-8", newline="\n")
    git(repo, "add", "README.md")
    monkeypatch.setattr(
        cba,
        "_added_rows_of_staged_backlog",
        lambda _repo: pytest.fail("the staged backlog diff must not be read"),
    )
    monkeypatch.setattr(
        cba,
        "check_ficha_contract",
        lambda _text: pytest.fail("no ficha may be read"),
    )

    assert cba.check_commit_local(repo, repo / "missing-message") == 0
    assert "SKIP" in capsys.readouterr().out


def test_421a_a03_backlog_plus_other_file_still_runs_local_subset(
    tmp_path: Path, capsys
) -> None:
    """a-03 negative control: a mixed staged commit still triggers admission."""
    repo = init_repo(tmp_path / "a03-mixed")
    ticket = "WOT-2026-421c"
    message_file = _stage_local_admission(
        repo,
        ticket,
        "alta local pendiente\n",
        with_other_file=True,
    )
    message_file.write_text(
        _local_valid_receipt_message(repo, ticket), encoding="utf-8", newline="\n"
    )

    assert cba.check_commit_local(repo, message_file) == 0
    assert "RECIBO_COHERENTE" in capsys.readouterr().out


def test_421a_a04_local_and_historical_paths_share_receipt_helpers(
    tmp_path: Path,
) -> None:
    """a-04: local and historical hooks give the same real verdicts."""
    repo = init_repo(tmp_path / "a04-positive")
    ticket = "WOT-2026-421d"
    candidate = row(ticket)
    receipt = build_recibo(repo, ticket, candidate, [backlog_surface(repo)])
    message = msg_with_recibo("alta local valida", receipt)
    message_file = _stage_local_admission(repo, ticket, message)

    local_code = cba.check_commit_local(repo, message_file)
    assert local_code == 0
    git(repo, "commit", "-m", message)
    historical_code, _lines, _findings = cba.audit_range(
        repo,
        "HEAD^",
        "HEAD",
        [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES],
    )
    assert historical_code == 0
    assert local_code == historical_code

    invalid_repo = init_repo(tmp_path / "a04-negative")
    invalid_ticket = "WOT-2026-421e"
    invalid_message_file = _stage_local_admission(
        invalid_repo, invalid_ticket, "alta local pendiente\n"
    )
    invalid_message_file.write_text(
        _local_receipt_message(invalid_ticket), encoding="utf-8", newline="\n"
    )
    invalid_local_code = cba.check_commit_local(invalid_repo, invalid_message_file)
    assert invalid_local_code == 1
    git(invalid_repo, "commit", "-F", str(invalid_message_file))
    invalid_historical_code, _lines, _findings = cba.audit_range(
        invalid_repo,
        "HEAD^",
        "HEAD",
        [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES],
    )
    assert invalid_historical_code == 1
    assert invalid_local_code == invalid_historical_code

    assert "parse_recibos_from_message" in inspect.getsource(cba._audit_commit)
    assert "check_ficha_contract" in inspect.getsource(cba._c14_finding)
    assert "_audit_closeout" in inspect.getsource(run_backlog_admission_check)


def test_421a_editing_existing_row_does_not_require_receipt(
    tmp_path: Path,
) -> None:
    """Editing an admitted row is not a new local admission."""
    ticket = "WOT-2026-421f"
    repo = init_repo(tmp_path / "edit", backlog_extra=row(ticket))
    backlog = repo / BACKLOG_REL
    backlog.write_text(
        backlog.read_text(encoding="utf-8").replace(
            "ficha de prueba", "titulo editado", 1
        ),
        encoding="utf-8",
        newline="\n",
    )
    git(repo, "add", BACKLOG_REL)
    message_file = repo / "COMMIT_MSG"
    message_file.write_text("edicion sin recibo\n", encoding="utf-8", newline="\n")

    assert cba.check_commit_local(repo, message_file) == 0


def test_421a_missing_ficha_is_rejected_after_valid_receipt(
    tmp_path: Path, capsys
) -> None:
    """A new row with a receipt but no ficha hits FICHA_NO_PRESENTE."""
    repo = init_repo(tmp_path / "missing-ficha")
    ticket = "WOT-2026-421g"
    message_file = _stage_local_admission(
        repo, ticket, "alta local pendiente\n", with_ficha=False
    )
    message_file.write_text(
        _local_valid_receipt_message(repo, ticket), encoding="utf-8", newline="\n"
    )

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert "FICHA_NO_PRESENTE" in output
    assert ticket in output


def test_421a_invalid_ficha_contract_is_rejected_with_real_cause(
    tmp_path: Path, capsys
) -> None:
    """A malformed ficha reports the cause returned by its contract checker."""
    repo = init_repo(tmp_path / "invalid-ficha")
    ticket = "WOT-2026-421h"
    message_file = _stage_local_admission(repo, ticket, "alta local pendiente\n")
    message_file.write_text(
        _local_valid_receipt_message(repo, ticket), encoding="utf-8", newline="\n"
    )
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text("redactada_por: codex\n", encoding="utf-8", newline="\n")
    git(repo, "add", str(ficha.relative_to(repo)))

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert cba.CAUSA_VALOR_FUERA_VOCAB in output


def test_421a_local_ficha_is_read_from_index_not_working_tree(
    tmp_path: Path,
) -> None:
    """A post-stage working-tree edit cannot change the local verdict."""
    repo = init_repo(tmp_path / "staged-ficha")
    ticket = "WOT-2026-421i"
    message_file = _stage_local_admission(repo, ticket, "alta local pendiente\n")
    message_file.write_text(
        _local_valid_receipt_message(repo, ticket), encoding="utf-8", newline="\n"
    )
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text("redactada_por: codex\n", encoding="utf-8", newline="\n")

    assert cba.check_commit_local(repo, message_file) == 0


def test_421a_local_measurement_error_returns_two(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A staged-surface measurement failure follows the documented rc=2 path."""
    repo = init_repo(tmp_path / "measurement-error")

    def fail(_repo: Path) -> bool:
        raise cba.MeasurementError("git staged probe failed")

    monkeypatch.setattr(cba, "_staged_backlog_touched", fail)

    assert cba.check_commit_local(repo, repo / "missing-message") == 2
    assert "MEDICION_FALLIDA" in capsys.readouterr().out


def test_421a_cola_apta_keeps_admision_recibo_conforme_signature(
    tmp_path: Path,
) -> None:
    """The independent ficha loader still calls the unchanged helper API."""
    ficha = tmp_path / "FICHA_WOT-2026-421e.md"
    ficha.write_text("redactada_por: co\n", encoding="utf-8", newline="\n")
    cba.persistir_admision_recibo(ficha, "conforme", 0)

    assert cola_apta._ficha_admission_conforme(ficha) is True


def test_421a_commit_admission_installer_preserves_foreign_legacy_node(
    tmp_path: Path, monkeypatch
) -> None:
    """The optional installer follows the native-hook no-clobber contract."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "commit-msg").write_text("#!/bin/sh\n# pre-commit\n", encoding="utf-8")
    foreign = hooks / "commit-msg.legacy"
    foreign.write_text("foreign\n", encoding="utf-8")
    monkeypatch.setattr(cpa, "effective_hooks_dir", lambda _root: hooks)

    assert cpa.install_commit_admission_hook(tmp_path) == 1
    assert foreign.read_text(encoding="utf-8") == "foreign\n"

    foreign.unlink()
    assert cpa.install_commit_admission_hook(tmp_path) == 0
    installed = foreign.read_text(encoding="utf-8")
    assert cpa.COMMIT_ADMISSION_SENTINEL in installed
    assert "--native-commit-msg" in installed


def test_421a_commit_admission_installer_reports_install_command(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A missing managed hook reports the complete admission install command."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "commit-msg").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(cpa, "effective_hooks_dir", lambda _root: hooks)

    assert cpa.install_commit_admission_hook(tmp_path) == 1
    assert cpa.COMMIT_ADMISSION_INSTALL_COMMAND in capsys.readouterr().err


def test_421a_native_commit_admission_delegates_to_local_function(
    tmp_path: Path, monkeypatch
) -> None:
    """The native mode calls the shared local checker instead of duplicating it."""
    message_file = tmp_path / "COMMIT_MSG"
    message_file.write_text("message\n", encoding="utf-8")
    calls: list[tuple[Path, Path]] = []

    class FakeAdmission:
        @staticmethod
        def check_commit_local(root: Path, message: Path) -> int:
            calls.append((root, message))
            return 7

    monkeypatch.setattr(cpa, "_load_backlog_admission_module", lambda: FakeAdmission)

    assert cpa.native_commit_admission(tmp_path, message_file) == 7
    assert calls == [(tmp_path, message_file)]


def test_alta_nueva_rechaza_id_con_mas_de_una_letra(tmp_path: Path, capsys) -> None:
    """El predicado comun rechaza 2+ letras y conserva 401a como control positivo.

    Before: se preparan IDs de alta nuevos con dos, tres y una letra.
    During: se validan identidad de recibo y nombre de ficha por sus caminos
        publicos.
    After: los IDs invalidos nombran la causa y 401a queda conforme.
    """
    for ticket in ("WOT-2026-245aa", "WOT-2026-245ab", "WOT-2026-123aaa"):
        issues = cba._check_recibo_identity(
            {
                "recibo_version": cba.RECIBO_VERSION,
                "candidato_id": ticket,
                "candidato_contenido_sha": "sha256",
            }
        )
        assert any(cba.VER_ID_DE_MAS_DE_UNA_LETRA in issue for issue in issues)

    assert (
        cba._check_recibo_identity(
            {
                "recibo_version": cba.RECIBO_VERSION,
                "candidato_id": "WOT-2026-401a",
                "candidato_contenido_sha": "sha256",
            }
        )
        == []
    )

    repo = init_repo(tmp_path / "ficha-check")
    ficha = repo / ".agent" / "collaboration" / "FICHA_WOT-2026-245aa.md"
    ficha.write_text(FICHA_CARRIL_CONFORME, encoding="utf-8", newline="\n")
    assert cba.main(["--git-root", str(repo), "--check-ficha", str(ficha)]) == 1
    assert cba.VER_ID_DE_MAS_DE_UNA_LETRA in capsys.readouterr().out


def test_canon_numeracion_una_letra_y_numero_nuevo_al_agotar() -> None:
    """El canon explicita una letra, NNN nuevo al agotar y no renumeracion.

    Before: el documento canonico contiene el glosario de tickets.
    During: se leen las reglas de numeracion de altas nuevas.
    After: quedan fijadas las tres reglas requeridas por el ticket.
    """
    canon = (
        _REPO_ROOT / ".agent" / "rules" / "common" / "vocabulario_canonico.md"
    ).read_text(encoding="utf-8")
    assert "Un ID de ticket nuevo lleva una sola letra" in canon
    assert "agota las letras `[a-z]`" in canon
    assert "filas ya cerradas no se renumeran" in canon
    assert "historico de solo lectura" in canon


def test_402a_one_letter_legacy_ids_exact_set() -> None:
    """La excepcion historica es una lista cerrada y exactamente conocida.

    Before: el guard expone la allowlist historica.
    During: se compara contra el conjunto cerrado aprobado.
    After: cualquier ampliacion o perdida de un ID hace fallar este control.
    """
    assert (
        frozenset(
            {
                "WOT-2026-059aa",
                "WOT-2026-059ab",
                "WOT-2026-070aa",
                "WOT-2026-146aa",
                "WOT-2026-146ab",
                "WOT-2026-146ac",
                "WOT-2026-239aa",
                "WOT-2026-239ab",
                "WOT-2026-387ab",
            }
        )
        == cba.ONE_LETTER_LEGACY_IDS
    )


def test_402a_historic_double_letter_lifecycle_has_no_id_verdict(
    tmp_path: Path,
) -> None:
    """Las altas y bajas de IDs historicos no generan el veredicto de doble letra.

    Before: existe un repositorio temporal con una base anterior a tres altas.
    During: se anaden 146ab, 146ac y 239ab, despues se eliminan sus filas y se
        audita el rango completo desde la base original.
    After: ningun hallazgo del rango tiene ``ID_DE_MAS_DE_UNA_LETRA``; otros
        veredictos mecanicos, como ``SIN_RECIBO``, siguen siendo posibles.
    """
    repo = init_repo(tmp_path / "historic-lifecycle")
    base = git(repo, "rev-parse", "HEAD").strip()
    historic_ids = ("WOT-2026-146ab", "WOT-2026-146ac", "WOT-2026-239ab")
    for ticket in historic_ids:
        commit_alta(repo, row(ticket), f"alta historica {ticket}")

    backlog = repo / BACKLOG_REL
    remaining = backlog.read_text(encoding="utf-8")
    for ticket in historic_ids:
        remaining = "".join(
            line for line in remaining.splitlines(keepends=True) if ticket not in line
        )
    backlog.write_text(remaining, encoding="utf-8", newline="\n")
    git(repo, "add", BACKLOG_REL)
    git(repo, "commit", "-m", "bajas historicas")
    head = git(repo, "rev-parse", "HEAD").strip()

    _code, _lines, findings = cba.audit_range(
        repo,
        base,
        head,
        [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES],
        cutoff_sha="",
    )
    assert all(
        finding.get("veredicto") != cba.VER_ID_DE_MAS_DE_UNA_LETRA
        for finding in findings
    )


def test_402a_check_commit_local_rejects_new_double_letter_and_keeps_history(
    tmp_path: Path, capsys
) -> None:
    """El camino local distingue alta nueva, edicion historica y reapertura archivada.

    Before: se crean repositorios temporales Git con filas vivas y archivadas.
    During: se ejecuta la admision local sobre alta, edicion y reapertura.
    After: solo la alta nueva invalida obtiene el veredicto de doble letra.
    """
    invalid = init_repo(tmp_path / "invalid")
    invalid_message = _stage_local_admission(
        invalid, "WOT-2026-245aa", "alta doble letra\n"
    )
    assert cba.check_commit_local(invalid, invalid_message) == 1
    assert cba.VER_ID_DE_MAS_DE_UNA_LETRA in capsys.readouterr().out

    valid = init_repo(tmp_path / "valid")
    valid_message = _stage_local_admission(valid, "WOT-2026-401a", "alta valida\n")
    valid_message.write_text(
        _local_valid_receipt_message(valid, "WOT-2026-401a"),
        encoding="utf-8",
        newline="\n",
    )
    assert cba.check_commit_local(valid, valid_message) == 0
    capsys.readouterr()

    edited = init_repo(tmp_path / "edited", backlog_extra=row("WOT-2026-239aa"))
    backlog = edited / BACKLOG_REL
    backlog.write_text(
        backlog.read_text(encoding="utf-8").replace(
            "ficha de prueba", "titulo editado"
        ),
        encoding="utf-8",
        newline="\n",
    )
    git(edited, "add", BACKLOG_REL)
    edited_message = edited / "COMMIT_MSG"
    edited_message.write_text("edicion historica\n", encoding="utf-8", newline="\n")
    assert cba.check_commit_local(edited, edited_message) == 0

    reopened = init_repo(tmp_path / "reopened", archive_extra=row("WOT-2026-239aa"))
    reopened_message = _stage_local_admission(
        reopened, "WOT-2026-239aa", "reapertura historica\n"
    )
    reopened_message.write_text(
        _local_valid_receipt_message(reopened, "WOT-2026-239aa"),
        encoding="utf-8",
        newline="\n",
    )
    assert cba.check_commit_local(reopened, reopened_message) == 0


def test_402a_audit_range_rejects_new_double_letter_but_allows_legacy(tmp_path: Path):
    """El rango emite el nuevo veredicto solo para IDs nuevos no historicos.

    Before: se preparan dos rangos Git temporales, uno nuevo y uno historico.
    During: se audita cada rango con y sin recibo coherente.
    After: el rango nuevo devuelve rc 1 y el ID historico no dispara el
        veredicto de doble letra.
    """
    invalid = init_repo(tmp_path / "range-invalid")
    invalid_base = git(invalid, "rev-parse", "HEAD").strip()
    invalid_row = row("WOT-2026-245aa")
    invalid_receipt = build_recibo(
        invalid, "WOT-2026-245aa", invalid_row, [backlog_surface(invalid)]
    )
    commit_alta(
        invalid,
        invalid_row,
        msg_with_recibo("alta con dos letras", invalid_receipt),
    )
    invalid_head = commit_alta(
        invalid, row("WOT-2026-123aaa"), "alta con tres letras sin recibo"
    )
    invalid_code, _invalid_lines, invalid_findings = cba.audit_range(
        invalid,
        invalid_base,
        invalid_head,
        [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES],
        cutoff_sha="",
    )
    assert invalid_code == 1
    invalid_ids = {
        finding.get("candidato_id")
        for finding in invalid_findings
        if finding.get("veredicto") == cba.VER_ID_DE_MAS_DE_UNA_LETRA
    }
    assert invalid_ids == {"WOT-2026-245aa", "WOT-2026-123aaa"}

    legacy = init_repo(tmp_path / "range-legacy")
    legacy_base = git(legacy, "rev-parse", "HEAD").strip()
    legacy_row = row("WOT-2026-059aa")
    legacy_receipt = build_recibo(
        legacy, "WOT-2026-059aa", legacy_row, [backlog_surface(legacy)]
    )
    legacy_head = commit_alta(
        legacy,
        legacy_row,
        msg_with_recibo("alta historica permitida", legacy_receipt),
    )
    legacy_code, _legacy_lines, legacy_findings = cba.audit_range(
        legacy,
        legacy_base,
        legacy_head,
        [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES],
        cutoff_sha="",
    )
    assert legacy_code == 0
    assert all(
        finding.get("veredicto") != cba.VER_ID_DE_MAS_DE_UNA_LETRA
        for finding in legacy_findings
    )


def test_402a_ticket_cell_window_ignores_dependency_and_prose_mentions() -> None:
    """Las menciones fuera de las dos celdas de ticket no son altas nuevas.

    Before: se preparan ambos layouts de fila y una mencion en prosa.
    During: se extraen IDs usando la ventana de celdas del guard.
    After: solo el ID de la celda Ticket queda como candidato.
    """
    assert cba.row_line_ids(
        "| Media | WOT-2026-401a | depende de WOT-2026-245aa | prosa |"
    ) == {"WOT-2026-401a"}
    assert cba.row_line_ids("| WOT-2026-401a | pending | prosa WOT-2026-245aa |") == {
        "WOT-2026-401a"
    }


def test_402a_emit_recibo_rejects_double_letter_without_json(tmp_path: Path) -> None:
    """El emisor importa el predicado y conserva un corpus historico sin bloquear 401a.

    Before: se crea un repositorio temporal con un historico archivado y una
        ficha valida para 401a.
    During: se invoca el CLI de emision para un ID invalido y uno valido.
    After: el primero devuelve rc distinto de cero sin stdout y el segundo
        emite JSON.
    """
    root = tmp_path / "emit"
    ficha_dir = root / ".agent" / "collaboration"
    archive_dir = ficha_dir / "_archive"
    archive_dir.mkdir(parents=True)
    (ficha_dir / "backlog.md").write_text(HEADER, encoding="utf-8")
    (archive_dir / "backlog_done.md").write_text(
        HEADER + row("WOT-2026-239aa"), encoding="utf-8"
    )
    (ficha_dir / "FICHA_WOT-2026-401a.md").write_text(
        FICHA_CARRIL_CONFORME, encoding="utf-8"
    )
    for git_args in (
        ["init", "-b", "main"],
        ["config", "user.email", "builder@example.com"],
        ["config", "user.name", "Builder Test"],
        ["add", "."],
        ["commit", "-m", "base"],
    ):
        subprocess.run(
            ["git", "-C", str(root), *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )

    def emit(ticket: str) -> subprocess.CompletedProcess[str]:
        """Ejecuta el emisor contra el repositorio temporal.

        Before: ``ticket`` identifica el candidato de la prueba.
        During: lanza ``backlog_db_compare.py --emit-recibo`` sin mutar el
            checkout.
        After: devuelve stdout, stderr y rc del proceso.
        """
        return subprocess.run(
            [
                sys.executable,
                str(bdc.__file__),
                "--emit-recibo",
                "--git-root",
                str(root),
                "--candidato-id",
                ticket,
                "--row-text",
                row(ticket).rstrip("\n"),
                "--veredicto",
                "NUEVA",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    rejected = emit("WOT-2026-245aa")
    assert rejected.returncode != 0
    assert rejected.stdout == ""
    assert cba.VER_ID_DE_MAS_DE_UNA_LETRA in rejected.stderr

    accepted = emit("WOT-2026-401a")
    assert accepted.returncode == 0
    assert json.loads(accepted.stdout)["candidato_id"] == "WOT-2026-401a"


def _231u_motor(tmp_path: Path) -> tuple[Path, str]:
    """Create a motor with measurement commit A followed by current commit B.

    Before: ``tmp_path`` is an isolated temporary directory.
    During: creates a real Git motor, commits the one-line file, then moves its
        cited line in a second commit.
    After: returns ``(motor, sha_a)`` with B checked out on main.
    """
    motor = tmp_path / "motor"
    motor.mkdir()
    git(motor, "init", "-b", "main")
    git(motor, "config", "user.email", "test@example.com")
    git(motor, "config", "user.name", "Test")
    source = motor / "motor_src" / "evidencia.md"
    source.parent.mkdir()
    source.write_text("linea uno\n", encoding="utf-8")
    git(motor, "add", "motor_src/evidencia.md")
    git(motor, "commit", "-m", "evidencia A")
    revision_a = git(motor, "rev-parse", "HEAD").strip()
    source.write_text("linea nueva\nlinea uno\n", encoding="utf-8")
    git(motor, "add", "motor_src/evidencia.md")
    git(motor, "commit", "-m", "evidencia B")
    return motor, revision_a


def _231u_pending_commit(motor: Path, base_sha: str) -> str:
    """Create an unintegrated motor commit from ``base_sha``.

    Before: ``motor`` has main checked out and ``base_sha`` is reachable.
    During: creates branch ``pendiente``, commits a root file, and returns to main.
    After: returns the pending commit SHA.
    """
    git(motor, "switch", "-c", "pendiente", base_sha)
    (motor / "otro.md").write_text("pendiente\n", encoding="utf-8")
    git(motor, "add", "otro.md")
    git(motor, "commit", "-m", "commit pendiente")
    pending = git(motor, "rev-parse", "HEAD").strip()
    git(motor, "switch", "main")
    return pending


def _231u_link(repo: Path, motor: Path) -> None:
    """Point the destination link at the temporary motor without committing it.

    Before: ``repo`` has its destination config and ``motor`` is a Git root.
    During: replaces the link JSON with the motor root.
    After: the destination link is ready for scope resolution.
    """
    link = repo / ".agent" / "config" / "motor_destination_link.json"
    link.write_text(json.dumps({"motor_root": str(motor)}) + "\n", encoding="utf-8")


def _231u_receipt(ticket: str, *, sha: str | None, linea: int) -> str:
    """Build a repo_motor primary-source receipt for the motor evidence file.

    Before: ``ticket`` identifies the staged or committed admission.
    During: adds ``revision_motor`` only when ``sha`` is supplied.
    After: returns an ASCII YAML receipt with the requested citation line.
    """
    revision_line = f"  revision_motor: '{sha}'\n" if sha is not None else ""
    return (
        "delivery_authority: repo_motor\n"
        "PRIMARY_SOURCE_CHECK:\n"
        f"{revision_line}"
        "  estado: TIPIFICADA-FORMA\n"
        f"  candidato_id: {ticket}\n"
        "  semantica_certificada: false\n"
        "  comando: git ls-tree\n"
        "  cwd: .\n"
        "  root: .\n"
        "  fecha: 2026-12-24\n"
        "  rc: 0\n"
        "  universo:\n"
        "    motor_src: 1\n"
        "  conteo_total: 1\n"
        "  citas:\n"
        "    - ruta: motor_src/evidencia.md\n"
        f"      linea: {linea}\n"
        '      texto: "linea uno"\n'
    )


def _231u_stage(repo: Path, ticket: str, ficha_text: str) -> Path:
    """Stage a local admission with the supplied ficha and valid backlog message.

    Before: ``repo`` is an initialized destination and ``ticket`` is new.
    During: stages the backlog row and ficha, then writes the local receipt
        message expected by ``check_commit_local``.
    After: returns the commit message path.
    """
    message_file = _stage_local_admission(repo, ticket, "pendiente\n", with_ficha=False)
    ficha = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha.write_text(ficha_text, encoding="utf-8", newline="\n")
    git(repo, "add", str(ficha.relative_to(repo)))
    message_file.write_text(
        _local_valid_receipt_message(repo, ticket), encoding="utf-8", newline="\n"
    )
    return message_file


def test_231u_u08_missing_revision_after_cutoff_is_red(
    tmp_path: Path, monkeypatch
) -> None:
    """Before the cutoff is fixed; during three altas are checked; after only complete receipts pass."""
    repo = init_repo(tmp_path / "repo")
    motor, revision_a = _231u_motor(tmp_path)
    _231u_link(repo, motor)
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", base)
    monkeypatch.setattr(cba, "REVISION_MOTOR_CUTOFF_SHA", base)

    missing_ticket = "WOT-2026-901a"
    missing_commit = commit_alta_with_ficha(
        repo,
        row(missing_ticket),
        "alta sin revision",
        missing_ticket,
        _primary_trigger_ficha(_231u_receipt(missing_ticket, sha=None, linea=2)),
    )
    missing = cba._primary_source_finding(
        repo, {"id": missing_ticket, "commit": missing_commit}, []
    )
    assert missing is not None
    assert missing["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
    assert "revision_motor" in missing["motivos"][0]

    good_ticket = "WOT-2026-901b"
    good_commit = commit_alta_with_ficha(
        repo,
        row(good_ticket),
        "alta con revision",
        good_ticket,
        _primary_trigger_ficha(_231u_receipt(good_ticket, sha=revision_a, linea=1)),
    )
    good = cba._primary_source_finding(
        repo, {"id": good_ticket, "commit": good_commit}, []
    )
    assert good is not None
    assert good["veredicto"] == cba.VER_PRIMARY_SOURCE_CONFORME

    pending = _231u_pending_commit(motor, revision_a)
    pending_ticket = "WOT-2026-901c"
    pending_commit = commit_alta_with_ficha(
        repo,
        row(pending_ticket),
        "alta con revision pendiente",
        pending_ticket,
        _primary_trigger_ficha(_231u_receipt(pending_ticket, sha=pending, linea=1)),
    )
    rejected = cba._primary_source_finding(
        repo, {"id": pending_ticket, "commit": pending_commit}, []
    )
    assert rejected is not None
    assert rejected["veredicto"] == cba.VER_PRIMARY_SOURCE_NO_CONFORME
    assert "no es ancestro" in rejected["motivos"][0]


@pytest.mark.parametrize("quality", ["good", "bad"])
def test_231u_u09_cutoff_and_earlier_keep_old_rule(
    tmp_path: Path, monkeypatch, quality: str
) -> None:
    """Before the second alta becomes the cutoff; during both use old rules; after verdicts match the citation."""
    repo = init_repo(tmp_path / "repo")
    motor, _revision_a = _231u_motor(tmp_path)
    _231u_link(repo, motor)
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", base)
    linea = 2 if quality == "good" else 1

    first_ticket = "WOT-2026-902a"
    first_commit = commit_alta_with_ficha(
        repo,
        row(first_ticket),
        "alta primera",
        first_ticket,
        _primary_trigger_ficha(_231u_receipt(first_ticket, sha=None, linea=linea)),
    )
    second_ticket = "WOT-2026-902b"
    second_commit = commit_alta_with_ficha(
        repo,
        row(second_ticket),
        "alta segunda",
        second_ticket,
        _primary_trigger_ficha(_231u_receipt(second_ticket, sha=None, linea=linea)),
    )
    monkeypatch.setattr(cba, "REVISION_MOTOR_CUTOFF_SHA", second_commit)

    first = cba._primary_source_finding(
        repo, {"id": first_ticket, "commit": first_commit}, []
    )
    second = cba._primary_source_finding(
        repo, {"id": second_ticket, "commit": second_commit}, []
    )
    assert first is not None
    assert second is not None
    expected = (
        cba.VER_PRIMARY_SOURCE_CONFORME
        if quality == "good"
        else cba.VER_PRIMARY_SOURCE_NO_CONFORME
    )
    assert first["veredicto"] == expected
    assert second["veredicto"] == expected
    if quality == "bad":
        assert "no contiene el texto citado" in first["motivos"][0]
        assert "revision_motor" not in first["motivos"][0]


def test_231u_u10_revision_before_cutoff_is_honored(
    tmp_path: Path, monkeypatch
) -> None:
    """Before the alta is made with A; during an empty cutoff commit follows; after the alta remains conforming."""
    repo = init_repo(tmp_path / "repo")
    motor, revision_a = _231u_motor(tmp_path)
    _231u_link(repo, motor)
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", base)
    ticket = "WOT-2026-903a"
    alta = commit_alta_with_ficha(
        repo,
        row(ticket),
        "alta anterior al corte",
        ticket,
        _primary_trigger_ficha(_231u_receipt(ticket, sha=revision_a, linea=1)),
    )
    git(repo, "commit", "--allow-empty", "-m", "corte revision motor")
    cutoff_sha = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "REVISION_MOTOR_CUTOFF_SHA", cutoff_sha)

    finding = cba._primary_source_finding(repo, {"id": ticket, "commit": alta}, [])
    assert finding is not None
    assert finding["veredicto"] == cba.VER_PRIMARY_SOURCE_CONFORME


def test_231u_u11_commit_msg_requires_revision(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before the local cutoff is active; during a staged ficha omits the field; after commit-msg rejects it."""
    repo = init_repo(tmp_path / "repo")
    motor, _revision_a = _231u_motor(tmp_path)
    _231u_link(repo, motor)
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", base)
    ticket = "WOT-2026-904a"
    message_file = _231u_stage(
        repo,
        ticket,
        _primary_trigger_ficha(_231u_receipt(ticket, sha=None, linea=2)),
    )

    assert cba.check_commit_local(repo, message_file) == 1
    output = capsys.readouterr().out
    assert cba.VER_PRIMARY_SOURCE_NO_CONFORME in output
    assert "revision_motor" in output


@pytest.mark.parametrize("revision_kind", ["ancestor", "pending"])
def test_231u_u12_commit_msg_accepts_revision_without_ancestry(
    tmp_path: Path, monkeypatch, capsys, revision_kind: str
) -> None:
    """Before local validation is active; during either SHA exists; after commit-msg accepts both."""
    repo = init_repo(tmp_path / "repo")
    motor, revision_a = _231u_motor(tmp_path)
    _231u_link(repo, motor)
    pending = _231u_pending_commit(motor, revision_a)
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", base)
    revision = revision_a if revision_kind == "ancestor" else pending
    ticket = "WOT-2026-905a"
    message_file = _231u_stage(
        repo,
        ticket,
        _primary_trigger_ficha(_231u_receipt(ticket, sha=revision, linea=1)),
    )

    assert cba.check_commit_local(repo, message_file) == 0
    assert "RECIBO_COHERENTE" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["no_trigger", "destination"])
def test_231u_u13_commit_msg_does_not_apply(
    tmp_path: Path, monkeypatch, capsys, kind: str
) -> None:
    """Before local validation is active; during the ficha is outside one scope; after both pass unchanged."""
    repo = init_repo(tmp_path / "repo")
    motor, _revision_a = _231u_motor(tmp_path)
    _231u_link(repo, motor)
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", base)
    ticket = "WOT-2026-906a"
    receipt = _231u_receipt(ticket, sha=None, linea=1)
    if kind == "no_trigger":
        ficha = "redactada_por: co\n" + receipt
    else:
        ficha = _primary_trigger_ficha(
            receipt.replace(
                "delivery_authority: repo_motor\n",
                "delivery_authority: repo_destino\n",
                1,
            )
        )
    message_file = _231u_stage(repo, ticket, ficha)

    assert cba.check_commit_local(repo, message_file) == 0
    assert "RECIBO_COHERENTE" in capsys.readouterr().out


def _admission_model_pairs() -> dict[str, tuple[str, str]]:
    """Selecciona pares del mapa por familia sin fijar nombres de modelos.

    Before: el mapa canonico de ``ensemble_dispatch`` esta disponible.
    During: descarta modelos nulos y comprueba cada par con ``model_family``.
    After: devuelve un triador, dos lentes de familias distintas y un revisor
        de la familia de la primera lente pero con otro backend.
    """
    from scripts import ensemble_dispatch as ed
    from scripts.check_loop_execution import model_family

    by_family: dict[str, list[tuple[str, str]]] = {}
    for (backend, model), family in ed.MODEL_FAMILY_MAP.items():
        if model is None:
            continue
        pair = (backend, model)
        if model_family(*pair) != family:
            raise AssertionError(f"pareja no resoluble en su familia: {pair}")
        by_family.setdefault(family, []).append(pair)
    same_family = next(
        pairs
        for pairs in by_family.values()
        if len({backend for backend, _model in pairs}) >= 2
    )
    lens_one = same_family[0]
    reviewer = next(pair for pair in same_family if pair[0] != lens_one[0])
    lens_two_family = next(
        family for family in by_family if family != model_family(*lens_one)
    )
    lens_two = by_family[lens_two_family][0]
    triador_family = next(
        family
        for family in by_family
        if family not in {model_family(*lens_one), lens_two_family}
    )
    return {
        "triador": by_family[triador_family][0],
        "lente_1": lens_one,
        "lente_2": lens_two,
        "revisor": reviewer,
    }


def _admission_tr_ficha(pairs: dict[str, tuple[str, str]], extra: str = "") -> str:
    """Construye una ficha TR con las parejas seleccionadas del mapa.

    Before: ``pairs`` contiene las cuatro parejas de backend y modelo.
    During: compone la cabecera de carril y las declaraciones de c-14.
    After: devuelve texto de ficha listo para una prueba de admision.
    """
    return (
        FICHA_CARRIL_CONFORME.replace("redactada_por: co", "redactada_por: tr")
        + f"triador_modelo: {pairs['triador'][0]}|{pairs['triador'][1]}\n"
        + f"lente_1: {pairs['lente_1'][0]}|{pairs['lente_1'][1]}|APPROVE\n"
        + f"lente_2: {pairs['lente_2'][0]}|{pairs['lente_2'][1]}|APPROVE\n"
        + extra
    )


def test_104v_v01_same_family_reviewer_rejected_by_both_admission_paths(
    tmp_path, capsys
) -> None:
    """v-01: revisor y lente de la misma familia rechazan la admision TR.

    Before: la ficha declara un revisor de la familia de ``lente_1``.
    During: ``--check-ficha`` valida la ficha temporal.
    After: devuelve rc 1 y nombra ``revisor:`` y ``lente_1``.
    """
    pairs = _admission_model_pairs()
    reviewer = f"revisor: {pairs['revisor'][0]}|{pairs['revisor'][1]}|APPROVE\n"
    ordered = (
        FICHA_CARRIL_CONFORME.replace("redactada_por: co", "redactada_por: tr")
        + f"triador_modelo: {pairs['triador'][0]}|{pairs['triador'][1]}\n"
        + f"lente_2: {pairs['lente_2'][0]}|{pairs['lente_2'][1]}|APPROVE\n"
        + f"lente_1: {pairs['lente_1'][0]}|{pairs['lente_1'][1]}|APPROVE\n"
        + reviewer
    )
    for index, text in enumerate((_admission_tr_ficha(pairs, reviewer), ordered)):
        ficha = tmp_path / f"FICHA_v01_{index}.md"
        ficha.write_text(text, encoding="utf-8", newline="\n")
        assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 1
        output = capsys.readouterr().out
        assert "revisor:" in output and "lente_1" in output
        assert "revisor: y lente_2" not in output


def test_104v_v02_same_evidence_file_rejected_in_all_path_spellings(
    tmp_path, capsys
) -> None:
    """v-02: igualdad de informe rechaza rutas cortas, largas y con barras.

    Before: tres fichas citan un mismo informe con grafias distintas.
    During: ``--check-ficha`` procesa cada ficha temporal.
    After: las tres devuelven rc 1 y nombran las dos claves de evidencia.
    """
    pairs = _admission_model_pairs()
    cases = (
        ("docs/reports/X.md", "X.md"),
        ("X.md", "docs/reports/X.md"),
        (r"DOCS\REPORTS\X.MD", "x.md"),
    )
    for index, (lens_file, reviewer_file) in enumerate(cases):
        ficha = tmp_path / f"FICHA_v02_{index}.md"
        ficha.write_text(
            _admission_tr_ficha(
                pairs,
                f"evidencia_lente_1: {lens_file}\n"
                f"evidencia_lente_2: other_{index}.md\n"
                f"revisor: {pairs['triador'][0]}|{pairs['triador'][1]}|APPROVE\n"
                f"evidencia_revisor: {reviewer_file}\n",
            ),
            encoding="utf-8",
            newline="\n",
        )
        assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 1
        output = capsys.readouterr().out
        assert "evidencia_lente_1" in output and "evidencia_revisor" in output


def test_104v_v03_reviewer_shape_verdict_and_family_fail_closed(
    tmp_path, capsys
) -> None:
    """v-03: las cuatro formas invalidas de revisor devuelven rc 1 o 2.

    Before: se preparan forma corta, repetida, CHANGES y familia desconocida.
    During: ``--check-ficha`` ejecuta cada caso temporal.
    After: los rc son 1, 1, 1 y 2, respectivamente.
    """
    pairs = _admission_model_pairs()
    reviewer = pairs["triador"]
    cases = (
        f"revisor: {reviewer[0]}|{reviewer[1]}\n",
        f"revisor: {reviewer[0]}|{reviewer[1]}|APPROVE\n"
        f"revisor: {reviewer[0]}|{reviewer[1]}|APPROVE\n",
        f"revisor: {reviewer[0]}|{reviewer[1]}|CHANGES\n",
        "revisor: inventado_xyz|no-existe|APPROVE\n",
    )
    expected_codes = (1, 1, 1, 2)
    for index, (extra, expected) in enumerate(zip(cases, expected_codes, strict=True)):
        ficha = tmp_path / f"FICHA_v03_{index}.md"
        ficha.write_text(
            _admission_tr_ficha(pairs, extra), encoding="utf-8", newline="\n"
        )
        assert (
            cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)])
            == expected
        )
        output = capsys.readouterr().out
        if expected == 2:
            assert "MEDICION_FALLIDA:" in output


def test_104v_v04_valid_and_non_collision_evidence_cases_are_accepted(
    tmp_path, capsys
) -> None:
    """v-04: las colisiones aparentes que no son el mismo fichero no rechazan.

    Before: se preparan informes distintos, ignorados o compartidos.
    During: ``--check-ficha`` procesa seis fichas temporales.
    After: todos los casos devuelven rc 0.
    """
    pairs = _admission_model_pairs()
    reviewer = f"revisor: {pairs['triador'][0]}|{pairs['triador'][1]}|APPROVE\n"
    details = (
        reviewer
        + "evidencia_lente_1: lens_one.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: review.md\n",
        reviewer
        + "evidencia_lente_1: a/X.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: b/X.md\n",
        reviewer
        + "evidencia_lente_1: OTRA_X.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: X.md\n",
        reviewer
        + "evidencia_lente_1: APPROVE sobre FICHA_Z.md, informe a.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: APPROVE sobre FICHA_Z.md, informe b.md\n",
        reviewer
        + "evidencia_lente_1: common.md\n"
        + "evidencia_lente_2: common.md\n"
        + "evidencia_revisor: review.md\n",
        reviewer
        + "evidencia_lente_1: lens_one.md\n"
        + "evidencia_lente_2: lens_two.md\n"
        + "evidencia_revisor: review.md\n"
        + "evidencia_revisor_previo: lens_one.md\n"
        + "## Cuerpo\n"
        + f"revisor: {pairs['lente_1'][0]}|{pairs['lente_1'][1]}|APPROVE\n",
    )
    for index, details_text in enumerate(details):
        ficha = tmp_path / f"FICHA_v04_{index}.md"
        ficha.write_text(
            _admission_tr_ficha(pairs, details_text), encoding="utf-8", newline="\n"
        )
        assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 0
        capsys.readouterr()


def test_104v_v05_missing_reviewer_and_shared_lens_report_only_warn(
    tmp_path, capsys
) -> None:
    """v-05: faltas y un informe comun son avisos no bloqueantes.

    Before: faltan revisor y evidencia propia, y dos lentes comparten informe.
    During: ``--check-ficha`` procesa ademas una ficha sin evidencias.
    After: ambos casos devuelven rc 0 y emiten AVISO.
    """
    pairs = _admission_model_pairs()
    text = _admission_tr_ficha(
        pairs,
        "evidencia_lente_1: common.md\nevidencia_lente_2: common.md\n",
    )
    ficha = tmp_path / "FICHA_v05.md"
    ficha.write_text(text, encoding="utf-8", newline="\n")
    assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "falta revisor:" in output
    assert "evidencia_revisor falta" in output
    assert "evidencia_lente_1 y evidencia_lente_2 citan el mismo fichero" in output

    ficha.write_text(_admission_tr_ficha(pairs), encoding="utf-8", newline="\n")
    assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 0
    assert "falta revisor:" in capsys.readouterr().out


def test_104v_v06_c14_pre_push_path_ignores_admission_only_reviewer(
    tmp_path, monkeypatch, capsys
) -> None:
    """v-06: c-14 y el pre-push siguen aceptando la ficha TR de v-01.

    Before: una ficha TR con revisor de familia compartida viaja en un alta.
    During: c-14 mide el commit y ``--check-tr-lenses`` mide la ficha.
    After: ambas rutas devuelven ``LENTES_TR_CONFORME``.
    """
    pairs = _admission_model_pairs()
    repo = init_repo(tmp_path)
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    ticket = "WOT-2026-104v"
    ficha = _admission_tr_ficha(
        pairs,
        f"revisor: {pairs['revisor'][0]}|{pairs['revisor'][1]}|APPROVE\n",
    )
    commit = commit_alta_with_ficha(repo, row(ticket), "alta v-01", ticket, ficha)
    finding = cba._c14_finding(repo, {"id": ticket, "commit": commit}, cutoff, [])
    assert finding["veredicto"] == cba.LENTES_TR_CONFORME
    path = repo / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    assert cba.main(["--check-tr-lenses", "--ficha", str(path)]) == 0
    assert "LENTES_TR_CONFORME" in capsys.readouterr().out


def _reset_repo_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: this test may inherit module state. During: replace the cache. After: the test owns an empty cache."""
    monkeypatch.setattr(sys.modules[__name__], "_REPO_TEMPLATES", {})


def test_104c_each_copy_has_its_own_origin(tmp_path, monkeypatch) -> None:
    """Before: no repository template is cached. During: create two copies of one key. After: each origin is its own external copy."""
    _reset_repo_templates(monkeypatch)
    first = init_repo(tmp_path / "first", "a", "b")
    second = init_repo(tmp_path / "second", "a", "b")

    first_origin = Path(git(first, "remote", "get-url", "origin").strip()).resolve()
    second_origin = Path(git(second, "remote", "get-url", "origin").strip()).resolve()
    template_root = _REPO_TEMPLATES[("a", "b")].root.resolve()

    assert first_origin == (tmp_path / "first" / "origin.git").resolve()
    assert second_origin == (tmp_path / "second" / "origin.git").resolve()
    assert first_origin != second_origin
    assert template_root not in first_origin.parents
    assert template_root not in second_origin.parents


def test_104c_using_a_copy_changes_nothing_else(tmp_path, monkeypatch) -> None:
    """Before: two repositories share one cached template. During: commit and push only in the first copy. After: the second and template remain unchanged."""
    _reset_repo_templates(monkeypatch)
    first = init_repo(tmp_path / "first", "a", "b")
    second = init_repo(tmp_path / "second", "a", "b")
    second_origin = Path(git(second, "remote", "get-url", "origin").strip())
    template = _REPO_TEMPLATES[("a", "b")]
    second_repo_manifest = _repo_manifest(second)
    second_origin_manifest = _repo_manifest(second_origin)
    template_manifest = _repo_manifest(template.root)
    base = git(second, "rev-parse", "HEAD").strip()

    new_row = row("WOT-2026-991")
    new_commit = commit_alta(first, new_row, "alta aislada")
    git(first, "push", "origin", "main")

    assert _repo_manifest(second) == second_repo_manifest
    assert _repo_manifest(second_origin) == second_origin_manifest
    assert _repo_manifest(template.root) == template_manifest
    assert git(first, "rev-parse", "origin/main").strip() == new_commit
    assert (
        git(tmp_path / "first" / "origin.git", "rev-parse", "main").strip()
        == new_commit
    )
    assert git(second, "rev-parse", "HEAD").strip() == base
    assert git(second_origin, "rev-parse", "main").strip() == base

    third = init_repo(tmp_path / "third", "a", "b")
    assert git(third, "rev-parse", "HEAD").strip() == base
    assert new_row not in (third / BACKLOG_REL).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [("changed", "README.md"), ("deleted", "README.md"), ("added", "added.txt")],
)
def test_104c_modified_template_is_reported(
    tmp_path, monkeypatch, mutation: str, expected: str
) -> None:
    """Before: a clean template is cached. During: change, delete, or add one file. After: the next copy reports that path and is not created."""
    _reset_repo_templates(monkeypatch)
    _repo_template("a", "b")
    template_root = _REPO_TEMPLATES[("a", "b")].root
    readme = template_root / "repo" / "README.md"

    if mutation == "changed":
        original = readme.stat()
        original_bytes = readme.read_bytes()
        changed_bytes = original_bytes.replace(b"repo", b"test")
        assert changed_bytes != original_bytes
        assert len(changed_bytes) == len(original_bytes)
        readme.write_bytes(changed_bytes)
        os.utime(readme, ns=(original.st_atime_ns, original.st_mtime_ns))
    elif mutation == "deleted":
        readme.unlink()
    else:
        (template_root / "repo" / "added.txt").write_text("added\n", encoding="utf-8")

    destination = tmp_path / "copy"
    with pytest.raises(AssertionError, match=expected):
        init_repo(destination, "a", "b")
    assert not destination.exists()


def test_104c_extra_rows_stay_in_their_own_base_commit(tmp_path, monkeypatch) -> None:
    """Before: four keys describe different backlog and archive extras. During: build one copy per key. After: each base commit contains only its own rows."""
    _reset_repo_templates(monkeypatch)
    backlog_row = row("WOT-2026-991")
    archive_row = row("WOT-2026-992")
    cases = (
        ("none", "", ""),
        ("backlog", backlog_row, ""),
        ("archive", "", backlog_row),
        ("both", backlog_row, archive_row),
    )

    for name, backlog_extra, archive_extra in cases:
        repo = init_repo(tmp_path / name, backlog_extra, archive_extra)
        assert git(repo, "show", f"HEAD:{BACKLOG_REL}") == HEADER + backlog_extra
        assert git(repo, "show", f"HEAD:{ARCHIVE_REL}") == "# Archivo\n" + archive_extra


def test_104c_failed_template_is_red_and_not_cached(tmp_path, monkeypatch) -> None:
    """Before: the template cache is empty. During: force two identical build failures, then restore the builder. After: the same exception escapes and a later build caches successfully."""
    _reset_repo_templates(monkeypatch)
    real_build = _build_repo
    seeded = RuntimeError("seeded template failure")

    def failing_build(root: Path, backlog_extra: str, archive_extra: str) -> Path:
        real_build(root, backlog_extra, archive_extra)
        raise seeded

    monkeypatch.setattr(sys.modules[__name__], "_build_repo", failing_build)
    for attempt in range(2):
        with pytest.raises(BaseException) as caught:
            init_repo(tmp_path / f"attempt-{attempt}", "a", "b")
        assert caught.value is seeded
        assert _REPO_TEMPLATES == {}

    monkeypatch.setattr(sys.modules[__name__], "_build_repo", real_build)
    repo = init_repo(tmp_path / "success", "a", "b")
    assert repo.is_dir()
    assert len(_REPO_TEMPLATES) == 1
    assert ("a", "b") in _REPO_TEMPLATES
    assert git(repo, "status", "--porcelain") == ""
    assert (
        git(repo, "rev-parse", "HEAD").strip()
        == git(repo, "rev-parse", "origin/main").strip()
    )


def test_104c_one_build_per_key(tmp_path, monkeypatch) -> None:
    """Before: the cache is empty. During: request two copies for one key and one for another. After: each key was built once."""
    _reset_repo_templates(monkeypatch)
    real_build = _build_repo
    built_keys = []

    def counting_build(root: Path, backlog_extra: str, archive_extra: str) -> Path:
        built_keys.append((backlog_extra, archive_extra))
        return real_build(root, backlog_extra, archive_extra)

    monkeypatch.setattr(sys.modules[__name__], "_build_repo", counting_build)
    init_repo(tmp_path / "first", "a", "b")
    init_repo(tmp_path / "second", "a", "b")
    init_repo(tmp_path / "third", "a", "c")

    assert built_keys == [("a", "b"), ("a", "c")]


def test_104c_template_survives_its_first_caller(tmp_path, monkeypatch) -> None:
    """Before: the cache is empty. During: delete the first nested copy and create a second one. After: one external template still serves a clean clone."""
    _reset_repo_templates(monkeypatch)
    real_build = _build_repo
    build_count = 0

    def counting_build(root: Path, backlog_extra: str, archive_extra: str) -> Path:
        nonlocal build_count
        build_count += 1
        return real_build(root, backlog_extra, archive_extra)

    monkeypatch.setattr(sys.modules[__name__], "_build_repo", counting_build)
    first_parent = tmp_path / "first"
    first_parent.mkdir()
    init_repo(first_parent / "inner", "a", "b")
    template_root = _REPO_TEMPLATES[("a", "b")].root.resolve()
    assert not template_root.is_relative_to(first_parent.resolve())

    for path in first_parent.rglob("*"):
        if path.is_file():
            path.chmod(path.stat().st_mode | stat.S_IWRITE)
    shutil.rmtree(first_parent)
    assert not first_parent.exists()

    second = init_repo(tmp_path / "second", "a", "b")
    assert git(second, "status", "--porcelain") == ""
    git(second, "fetch", "origin")
    assert (
        git(second, "rev-parse", "HEAD").strip()
        == git(second, "rev-parse", "origin/main").strip()
    )
    assert build_count == 1


def test_104c_template_is_built_under_the_git_ceiling(tmp_path, monkeypatch) -> None:
    """Before: the process ceiling is set to tmp_path. During: record the template root and ceiling while building. After: the template uses its strict parent ceiling and tmp_path is restored."""
    _reset_repo_templates(monkeypatch)
    real_build = _build_repo
    observed: dict[str, object] = {}

    def recording_build(root: Path, backlog_extra: str, archive_extra: str) -> Path:
        observed["root"] = root
        observed["ceiling"] = os.environ.get("GIT_CEILING_DIRECTORIES")
        return real_build(root, backlog_extra, archive_extra)

    monkeypatch.setattr(sys.modules[__name__], "_build_repo", recording_build)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    init_repo(tmp_path / "copy", "a", "b")

    root = observed["root"]
    ceiling = Path(observed["ceiling"])
    assert isinstance(root, Path)
    assert ceiling == root.parent
    assert ceiling in root.resolve().parents
    assert observed["ceiling"] != str(tmp_path)
    restored = os.environ.get("GIT_CEILING_DIRECTORIES") == str(tmp_path)
    assert restored, "GIT_CEILING_DIRECTORIES was not restored"


def _200c_text(
    triador: str,
    lenses: tuple[str, ...],
    reviewer: str | None = None,
    extra: str = "",
) -> str:
    """Construye una ficha TR con los modelos del encargo 200c.

    Before: ``triador`` y ``lenses`` son parejas ``backend|modelo``.
    During: compone c-14 y, opcionalmente, la declaracion del revisor.
    After: devuelve texto de ficha listo para las comprobaciones directas.
    """
    text = "redactada_por: tr\n" + f"triador_modelo: {triador}\n"
    text += "".join(
        f"lente_{index}: {lens}|APPROVE\n" for index, lens in enumerate(lenses, 1)
    )
    if reviewer is not None:
        text += f"revisor: {reviewer}|APPROVE\n"
    return text + extra


@pytest.mark.parametrize(
    ("triador", "reviewer", "lenses"),
    (
        (
            "claude|claude-opus-5-6",
            "codex|gpt-5.6-luna",
            ("opencode|nan/qwen4-35b-a3b", "claude|claude-sonnet-5-6"),
        ),
        (
            "codex|gpt-5.6-luna",
            "claude|claude-opus-5-6",
            ("opencode|nan/qwen4-35b-a3b", "claude|claude-sonnet-5-6"),
        ),
    ),
    ids=("opus-codex", "codex-opus"),
)
def test_200c_h01_requested_cell_is_admitted(
    tmp_path, capsys, triador, reviewer, lenses
) -> None:
    """Admite las dos celdas solicitadas por h-01.

    Before: triador, revisor y lentes proceden del registro real.
    During: ejecuta la admision TR directa.
    After: devuelve rc 0.
    """
    pairs = {
        "triador": tuple(triador.split("|", 1)),
        "revisor": tuple(reviewer.split("|", 1)),
        "lente_1": tuple(lenses[0].split("|", 1)),
        "lente_2": tuple(lenses[1].split("|", 1)),
    }
    ficha = tmp_path / "FICHA_200c_h01.md"
    ficha.write_text(
        _admission_tr_ficha(
            pairs,
            f"revisor: {reviewer}|APPROVE\n",
        ),
        encoding="utf-8",
        newline="\n",
    )
    assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 0
    assert "LENTES_TR_CONFORME" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("triador", "lenses"),
    (
        (
            "claude|claude-sonnet-5",
            ("claude|claude-sonnet-5-6", "opencode|nan/qwen4-35b-a3b"),
        ),
        (
            "claude|claude-sonnet-5-6",
            ("claude|claude-sonnet-5", "opencode|nan/qwen4-35b-a3b"),
        ),
        (
            "codex|gpt-5.6-luna",
            (
                "claude|claude-sonnet-5",
                "claude|claude-sonnet-5-6",
                "opencode|nan/qwen4-35b-a3b",
            ),
        ),
    ),
    ids=("sonnet5-sonnet", "sonnet-sonnet5", "codex-two-sonnets"),
)
def test_200c_h02_same_model_other_version_c14(triador, lenses) -> None:
    """Rechaza una misma linea de modelo aunque cambie la version.

    Before: cada ficha contiene el caso h-02 del encargo.
    During: ejecuta c-14 contra el registro real.
    After: devuelve rc 1, dos lineas y ambos modelos en el motivo.
    """
    rc, lines = cba.check_tr_lenses(_200c_text(triador, lenses))
    assert rc == 1 and len(lines) == 2
    reason = lines[1]
    assert ("triador" if triador.startswith("claude|") else "lentes") in reason
    assert "claude/claude-sonnet-5" in reason
    assert "claude/claude-sonnet-5-6" in reason


@pytest.mark.parametrize(
    ("reviewer", "lens"),
    (
        ("claude|claude-sonnet-5", "claude|claude-sonnet-5-6"),
        ("claude|claude-sonnet-5-6", "claude|claude-sonnet-5"),
    ),
    ids=("reviewer-sonnet5", "reviewer-sonnet"),
)
def test_200c_h02_same_model_other_version_reviewer(reviewer, lens) -> None:
    """Rechaza el choque del revisor con la lente por modelo.

    Before: el triador Codex y la lente Qwen hacen c-14 independiente.
    During: compara el revisor Sonnet con la otra lente Sonnet.
    After: devuelve rc 1 y nombra backend/modelo de la lente y del revisor.
    """
    text = _200c_text(
        "codex|gpt-5.6-luna",
        (lens, "opencode|nan/qwen4-35b-a3b"),
        reviewer,
    )
    rc, lines = cba.check_tr_admission(text)
    lens_slash = lens.replace("|", "/")
    reviewer_slash = reviewer.replace("|", "/")
    assert rc == 1 and len(lines) == 2
    assert lines[1].startswith("revisor: y lente_1")
    assert lens_slash in lines[1] and reviewer_slash in lines[1]


@pytest.mark.parametrize(
    ("triador", "lenses"),
    (
        (
            "claude|claude-opus-5-6",
            ("claude|claude-otra-9", "opencode|nan/qwen4-35b-a3b"),
        ),
        (
            "claude|claude-otra-9",
            ("claude|claude-sonnet-5-6", "opencode|nan/qwen4-35b-a3b"),
        ),
        (
            "codex|gpt-5.6-luna",
            (
                "claude|claude-otra-9",
                "claude|claude-sonnet-5-6",
                "opencode|nan/qwen4-35b-a3b",
            ),
        ),
    ),
    ids=("opus-x", "x-sonnet", "codex-x-sonnet"),
)
def test_200c_h03_unidentified_model_c14(triador, lenses) -> None:
    """Marca modelo no identificable sin convertirlo en medicion fallida.

    Before: X mantiene familia Claude pero no linea reconocida.
    During: c-14 compara modelos con el resolvedor canonico.
    After: devuelve rc 2 con solo lineas NO VERIFICABLE.
    """
    rc, lines = cba.check_tr_lenses(_200c_text(triador, lenses))
    assert (
        rc == 2 and lines and all(line.startswith("NO VERIFICABLE: ") for line in lines)
    )


def test_200c_h03_unidentified_reviewer() -> None:
    """Propaga no verificabilidad del revisor o de la lente.

    Before: la ficha combina X con modelos registrados.
    During: ejecuta admision sin evidencias adicionales.
    After: devuelve el rc contractual y una linea NO VERIFICABLE.
    """
    cases = (
        (
            "codex|gpt-5.6-luna",
            "claude|claude-otra-9",
            ("claude|claude-sonnet-5-6", "opencode|nan/qwen4-35b-a3b"),
            2,
        ),
    )
    for triador, reviewer, lenses, expected in cases:
        rc, lines = cba.check_tr_admission(_200c_text(triador, lenses, reviewer))
        assert rc == expected and any(
            line.startswith("NO VERIFICABLE: ") for line in lines
        )


def test_200c_h03_same_model_wins_over_unidentified() -> None:
    """Conserva el fallo de modelo junto a una lente X.

    Before: Opus repite el modelo en una lente y X no tiene linea reconocida.
    During: c-14 acumula motivos de rc 1 y rc 2.
    After: devuelve rc 1 con ambos tipos de linea.
    """
    rc, lines = cba.check_tr_lenses(
        _200c_text(
            "claude|claude-opus-5-6",
            (
                "claude|claude-otra-9",
                "claude|claude-opus-5-6",
                "opencode|nan/qwen4-35b-a3b",
            ),
        )
    )
    assert rc == 1 and any("mismo modelo" in line for line in lines)
    assert any(line.startswith("NO VERIFICABLE: ") for line in lines)


def test_200c_h03_unidentified_lens_of_other_family_passes() -> None:
    """Permite una lente X si es desconocida pero de familia distinta.

    Before: triador y revisor son Codex; X y Qwen son lentes.
    During: admision evalua c-14 y la regla de laboratorios.
    After: devuelve rc 0.
    """
    assert (
        cba.check_tr_admission(
            _200c_text(
                "codex|gpt-5.6-luna",
                ("claude|claude-otra-9", "opencode|nan/qwen4-35b-a3b"),
                "codex|gpt-5.6-luna",
            )
        )[0]
        == 0
    )


@pytest.mark.parametrize(
    ("triador", "reviewer", "lens_one", "common", "expected"),
    (
        (
            "codex|gpt-5.6-luna",
            "claude|claude-otra-9",
            "claude|claude-sonnet-5-6",
            True,
            1,
        ),
        (
            "codex|gpt-5.6-luna",
            "claude|claude-otra-9",
            "claude|claude-sonnet-5-6",
            False,
            2,
        ),
        (
            "claude|claude-opus-5-6",
            "codex|gpt-5.6-luna",
            "claude|claude-otra-9",
            True,
            1,
        ),
        (
            "claude|claude-opus-5-6",
            "codex|gpt-5.6-luna",
            "claude|claude-otra-9",
            False,
            2,
        ),
    ),
    ids=("codex-x-common", "codex-x-distinct", "opus-x-common", "opus-x-distinct"),
)
def test_200c_unverifiable_does_not_hide_common_evidence(
    tmp_path, capsys, triador, reviewer, lens_one, common, expected
) -> None:
    """No deja que X oculte una colision real de evidencia.

    Before: X produce NO VERIFICABLE y el informe puede ser comun o distinto.
    During: admision compara la evidencia de revisor y lente.
    After: el informe comun da rc 1 y el distinto rc 2.
    """
    reviewer_file = "common.md" if common else "review.md"
    lens_file = "common.md" if common else "lens.md"
    pairs = {
        "triador": tuple(triador.split("|", 1)),
        "revisor": tuple(reviewer.split("|", 1)),
        "lente_1": tuple(lens_one.split("|", 1)),
        "lente_2": ("opencode", "nan/qwen4-35b-a3b"),
    }
    ficha = tmp_path / "FICHA_200c_evidence.md"
    ficha.write_text(
        _admission_tr_ficha(
            pairs,
            f"revisor: {reviewer}|APPROVE\n"
            f"evidencia_lente_1: {lens_file}\n"
            "evidencia_lente_2: other.md\n"
            f"evidencia_revisor: {reviewer_file}\n",
        ),
        encoding="utf-8",
        newline="\n",
    )
    rc = cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)])
    output = capsys.readouterr().out
    assert rc == expected and "NO VERIFICABLE:" in output
    if common:
        assert "mismo fichero" in output


def test_200c_unverifiable_does_not_hide_bad_verdict() -> None:
    """Conserva CHANGES y X simultaneamente.

    Before: Opus tiene una lente X con CHANGES y una lente Qwen aprobada.
    During: c-14 reúne verdictos y no verificabilidad.
    After: devuelve rc 1 con ambas lineas.
    """
    text = _200c_text(
        "claude|claude-opus-5-6",
        ("claude|claude-otra-9", "opencode|nan/qwen4-35b-a3b"),
    ).replace(
        "lente_1: claude|claude-otra-9|APPROVE", "lente_1: claude|claude-otra-9|CHANGES"
    )
    rc, lines = cba.check_tr_lenses(text)
    assert rc == 1 and "solo APPROVE cuenta" in "\n".join(lines)
    assert any(line.startswith("NO VERIFICABLE: ") for line in lines)


@pytest.mark.parametrize(
    ("triador", "lenses"),
    (
        (
            "claude|claude-opus-5-6",
            ("claude|claude-sonnet-5-6", "anthropic_api|claude-haiku-5-5"),
        ),
        (
            "mistral_api|mistral-large-2512",
            ("mistral_api|codestral-2508", "llm7_api|mistral-Nemo-Instruct-2407"),
        ),
        (
            "claude|claude-opus-5-6",
            ("claude|claude-sonnet-5-6", "opencode|nan/qwen4-35b-a3b"),
        ),
        (
            "mistral_api|mistral-large-2512",
            ("mistral_api|codestral-2508", "opencode|nan/qwen4-35b-a3b"),
        ),
    ),
    ids=(
        "opus-sonnet-haiku",
        "mistral-codestral-nemo",
        "opus-sonnet-qwen",
        "mistral-codestral-qwen",
    ),
)
def test_200c_h04_lens_from_other_lab_than_triador(triador, lenses) -> None:
    """Comprueba los cuatro casos de independencia por laboratorio de h-04.

    Before: las dos primeras parejas comparten laboratorio y las dos ultimas no.
    During: c-14 mide modelo y laboratorio.
    After: devuelve rc 1, 1, 0 y 0 respectivamente.
    """
    rc, lines = cba.check_tr_lenses(_200c_text(triador, lenses))
    expected = 0 if "qwen" in lenses[1] else 1
    assert rc == expected
    if expected:
        assert any("laboratorio" in line for line in lines)


@pytest.mark.parametrize(
    ("triador", "reviewer", "lenses", "expected"),
    (
        (
            "codex|gpt-5.6-luna",
            "gemini|gemini-3.8-flash-high",
            ("groq_api|openai/gpt-oss-120b", "opencode|nan/gemma4"),
            1,
        ),
        (
            "codex|gpt-5.6-luna",
            "gemini|gemini-3.8-flash-high",
            ("groq_api|openai/gpt-oss-120b", "opencode|nan/qwen4-35b-a3b"),
            0,
        ),
        (
            "claude|claude-opus-5-6",
            "codex|gpt-5.6-luna",
            ("claude|claude-sonnet-5-6", "groq_api|openai/gpt-oss-120b"),
            1,
        ),
    ),
    ids=(
        "codex-gemini-gptoss-gemma",
        "codex-gemini-gptoss-qwen",
        "opus-codex-sonnet-gptoss",
    ),
)
def test_200c_h05_lens_from_other_lab_than_both(
    tmp_path, capsys, triador, reviewer, lenses, expected
) -> None:
    """Comprueba la misma lente distinta de triador y revisor.

    Before: cada fila es uno de los escenarios h-05.
    During: admision calcula laboratorios conjuntos.
    After: devuelve el rc esperado y nombra laboratorio en el fallo.
    """
    pairs = {
        "triador": tuple(triador.split("|", 1)),
        "revisor": tuple(reviewer.split("|", 1)),
        "lente_1": tuple(lenses[0].split("|", 1)),
        "lente_2": tuple(lenses[1].split("|", 1)),
    }
    ficha = tmp_path / "FICHA_200c_h05.md"
    ficha.write_text(
        _admission_tr_ficha(pairs, f"revisor: {reviewer}|APPROVE\n"),
        encoding="utf-8",
        newline="\n",
    )
    rc = cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)])
    output = capsys.readouterr().out
    assert rc == expected
    if expected:
        assert "laboratorio" in output


@pytest.mark.parametrize(
    ("case", "family"),
    ((0, "claude"), (1, "claude"), (2, "qwen")),
    ids=("triador", "revisor", "lente"),
)
def test_200c_h06_unknown_lab(monkeypatch, case, family) -> None:
    """Distingue laboratorio desconocido en triador, revisor y lente.

    Before: se clona el registro real y se elimina ``lab`` de una familia.
    During: c-14/admisión consultan el registro mutado.
    After: los tres escenarios producen el rc contractual.
    """
    import copy

    from scripts import ensemble_dispatch as ed

    config = copy.deepcopy(ed.load_motor_config())
    for entry in config["ensemble_registry"]["backend_keys"].values():
        if entry.get("family") == family:
            entry.pop("lab", None)
    monkeypatch.setattr(ed, "load_motor_config", lambda: config)
    cases = (
        (
            _200c_text(
                "claude|claude-opus-5-6",
                ("opencode|nan/qwen4-35b-a3b", "opencode|nan/gemma4"),
            ),
            2,
        ),
        (
            _200c_text(
                "codex|gpt-5.6-luna",
                ("opencode|nan/qwen4-35b-a3b", "opencode|nan/gemma4"),
                "claude|claude-sonnet-5",
            ),
            2,
        ),
        (
            _200c_text(
                "claude|claude-opus-5-6",
                ("claude|claude-sonnet-5-6", "opencode|nan/qwen4-35b-a3b"),
            ),
            1,
        ),
    )
    text, expected = cases[case]
    if case < 2:
        rc, lines = cba.check_tr_admission(text)
    else:
        rc, lines = cba.check_tr_lenses(text)
    assert rc == expected and any("laboratorio" in line for line in lines)


@pytest.mark.parametrize("case", ("opus", "deepseek"), ids=("opus", "deepseek"))
def test_200c_lab_uses_family_not_backend(tmp_path, capsys, case) -> None:
    """Usa la familia resuelta, no el nombre de backend, para el laboratorio.

    Before: una ficha usa DeepSeek por opencode como triador o revisor.
    During: ``--check-ficha`` atraviesa la puerta real de admision.
    After: ambos casos devuelven rc 0 y no emiten un falso laboratorio desconocido.
    """
    if case == "opus":
        pairs = {
            "triador": ("claude", "claude-opus-5-6"),
            "revisor": ("opencode", "nan/deepseek-v4-flash"),
            "lente_1": ("codex", "gpt-5.6-luna"),
            "lente_2": ("opencode", "nan/qwen4-35b-a3b"),
        }
    else:
        pairs = {
            "triador": ("opencode", "nan/deepseek-v4-flash"),
            "revisor": ("codex", "gpt-5.6-luna"),
            "lente_1": ("claude", "claude-sonnet-5-6"),
            "lente_2": ("opencode", "nan/qwen4-35b-a3b"),
        }
    text = _admission_tr_ficha(
        pairs,
        f"revisor: {pairs['revisor'][0]}|{pairs['revisor'][1]}|APPROVE\n",
    )
    ficha = tmp_path / f"FICHA_200c_{case}.md"
    ficha.write_text(text, encoding="utf-8", newline="\n")
    assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 0
    assert "MEDICION_FALLIDA" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "mode", ("missing", "broken", "shape"), ids=("missing", "broken", "shape")
)
def test_200c_unreadable_registry(tmp_path, monkeypatch, mode) -> None:
    """Convierte las tres formas de registro ilegible en rc 2.

    Before: agents.json falta, es JSON roto o carece de ensemble_registry.
    During: c-14 y admision consultan el loader controlado.
    After: ambos caminos devuelven MEDICION_FALLIDA sin excepcion.
    """
    if mode == "shape":
        monkeypatch.setattr("scripts.ensemble_dispatch.load_motor_config", lambda: {})
    else:
        import scripts.ensemble_dispatch as ed

        root = tmp_path / mode
        monkeypatch.setattr(ed, "MOTOR_ROOT", root)
        config_path = root / ".agent" / "config"
        config_path.mkdir(parents=True)
        if mode == "broken":
            (config_path / "agents.json").write_text("{", encoding="utf-8")
    text = _200c_text(
        "codex|gpt-5.6-luna",
        ("claude|claude-sonnet-5-6", "opencode|nan/qwen4-35b-a3b"),
    )
    c14_rc, c14_lines = cba.check_tr_lenses(text)
    admission_rc, admission_lines = cba.check_tr_admission(text)
    assert c14_rc == 2 and admission_rc == 2
    assert c14_lines[0].startswith("MEDICION_FALLIDA: ")
    assert admission_lines[0].startswith("MEDICION_FALLIDA: ")


@pytest.mark.parametrize(
    "verdict", ("CHANGES", "APPROVE"), ids=("bad-verdict", "same-model")
)
def test_200c_unreadable_registry_does_not_hide_failures(
    tmp_path, monkeypatch, verdict
) -> None:
    """Reune motivos rc 1 con el registro ilegible.

    Before: el registro no se puede cargar y la ficha tiene un fallo propio.
    During: c-14 calcula primero verdictos/modelos y despues el registro.
    After: devuelve rc 1 con MEDICION_FALLIDA y el motivo rc 1.
    """
    monkeypatch.setattr("scripts.ensemble_dispatch.load_motor_config", lambda: {})
    lens = (
        "claude|claude-opus-5-6" if verdict == "APPROVE" else "claude|claude-sonnet-5-6"
    )
    text = _200c_text(
        "claude|claude-opus-5-6",
        (lens, "opencode|nan/qwen4-35b-a3b"),
    )
    if verdict == "CHANGES":
        text = text.replace(
            "lente_1: claude|claude-sonnet-5-6|APPROVE",
            "lente_1: claude|claude-sonnet-5-6|CHANGES",
        )
    rc, lines = cba.check_tr_lenses(text)
    output = "\n".join(lines)
    assert rc == 1 and any(line.startswith("MEDICION_FALLIDA: ") for line in lines)
    assert ("solo APPROVE cuenta" if verdict == "CHANGES" else "mismo modelo") in output


@pytest.mark.parametrize("bad", (True, False), ids=("bad", "good"))
def test_200c_h07_closeout_sees_the_same(bad, tmp_path, monkeypatch) -> None:
    """Mantiene el veredicto de c-14 en el closeout.

    Before: un alta temporal contiene lentes independientes o el mismo modelo.
    During: ``_audit_closeout`` lee la ficha desde el commit de alta.
    After: el hallazgo es conforme solo en el caso bueno.
    """
    repo = init_repo(tmp_path / ("bad" if bad else "good"))
    cutoff = git(repo, "rev-parse", "HEAD").strip()
    ticket = "WOT-2026-200c"
    ficha = _200c_text(
        "claude|claude-opus-5-6",
        (
            "claude|claude-sonnet-5-6",
            "claude|claude-haiku-5-5" if bad else "opencode|nan/qwen4-35b-a3b",
        ),
    )
    candidate = row(ticket)
    surface = backlog_surface(repo)
    recibo = build_recibo(repo, ticket, candidate, [surface])
    commit_alta_with_ficha(
        repo, candidate, msg_with_recibo("alta 200c", recibo), ticket, ficha
    )
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", cutoff)
    _code, lines, _skipped, findings = cba._audit_closeout(repo, cutoff_sha=cutoff)
    assert any(
        f["veredicto"] == (cba.LENTES_TR_NO_CONFORME if bad else cba.LENTES_TR_CONFORME)
        for f in findings
    )
    assert ("LENTES_TR_NO_CONFORME" in "\n".join(lines)) is bad


def test_200c_missing_reviewer_only_warns(tmp_path, capsys) -> None:
    """La ausencia de revisor conserva el aviso no bloqueante.

    Before: la ficha tiene dos lentes independientes y no declara revisor.
    During: admision evalua c-14 y la cabecera.
    After: devuelve rc 0 y el aviso de siempre.
    """
    ficha = tmp_path / "FICHA_200c_missing_reviewer.md"
    ficha.write_text(
        _admission_tr_ficha(
            {
                "triador": ("claude", "claude-opus-5-6"),
                "lente_1": ("claude", "claude-sonnet-5-6"),
                "lente_2": ("opencode", "nan/qwen4-35b-a3b"),
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    assert cba.main(["--check-ficha", str(ficha), "--git-root", str(tmp_path)]) == 0
    assert "falta revisor:" in capsys.readouterr().out


def test_200c_repeated_lens_counts_once() -> None:
    """Una lente repetida no crea una pareja adicional.

    Before: Sonnet aparece dos veces y Qwen aporta la segunda identidad.
    During: c-14 deduplica por backend/modelo declarado.
    After: devuelve rc 0.
    """
    assert (
        cba.check_tr_lenses(
            _200c_text(
                "claude|claude-opus-5-6",
                (
                    "claude|claude-sonnet-5-6",
                    "claude|claude-sonnet-5-6",
                    "opencode|nan/qwen4-35b-a3b",
                ),
            )
        )[0]
        == 0
    )


def test_200c_same_model_by_two_transports_is_a_pair() -> None:
    """Dos transportes del mismo modelo cuentan como pareja distinta.

    Before: Qwen usa opencode y kilo con el mismo nombre de modelo.
    During: c-14 deduplica por backend y compara la pareja por modelo.
    After: devuelve rc 1 con el literal ``comparten familia``.
    """
    rc, lines = cba.check_tr_lenses(
        _200c_text(
            "claude|claude-opus-5-6",
            ("opencode|nan/qwen4-35b-a3b", "kilo|nan/qwen4-35b-a3b"),
        )
    )
    assert rc == 1 and any("comparten familia" in line for line in lines)


def test_200c_single_unresolved_lens_is_a_failed_measurement() -> None:
    """Una sola lente desconocida se mide antes de aplicar el cardinal.

    Before: el triador resuelve y la unica lente no resuelve familia.
    During: c-14 resuelve todas las familias antes de contar lentes unicas.
    After: devuelve rc 2 con MEDICION_FALLIDA.
    """
    rc, lines = cba.check_tr_lenses(
        _200c_text("claude|claude-opus-5-6", ("inventado_xyz|no-existe",))
    )
    assert rc == 2 and lines[0].startswith("MEDICION_FALLIDA: ")


def test_200c_no_table_reviewer_literal() -> None:
    """Conserva el literal contractual para una familia sin tabla.

    Before: revisor y lente Qwen comparten una familia sin tabla de lineas.
    During: admision compara la ficha mediante ``check_tr_admission``.
    After: devuelve rc 1 y confirma el prefijo literal del motivo.
    """
    rc, lines = cba.check_tr_admission(
        _200c_text(
            "claude|claude-opus-5-6",
            ("opencode|nan/qwen4-35b-a3b", "codex|gpt-5.6-luna"),
            "opencode|nan/qwen4-35b-a3b",
        )
    )
    literal_present = any(
        line.startswith("revisor: y lente_1 son de la familia qwen") for line in lines
    )
    assert rc == 1
    assert literal_present


_231W_LANZADOR = r"""
import json
import sys
from pathlib import Path

base = sys.argv[2]
registro = Path(sys.argv[3])
sys.path.insert(0, sys.argv[1])
import scripts.check_backlog_admission as cba
# BORRA
for nombre in ("PRIMARY_SOURCE_CUTOFF_SHA", "REVISION_MOTOR_CUTOFF_SHA", "LENSES_CUTOFF_SHA"):
    if not hasattr(cba, nombre):
        print(f"FALTA EL CORTE {nombre}")
        sys.exit(97)
    setattr(cba, nombre, base)

def _audita_subprocess(event, args):
    if event != "subprocess.Popen":
        return
    command = args[1]
    if isinstance(command, (list, tuple)):
        command = [str(item) for item in command]
    else:
        command = [str(command)]
    with registro.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps({"args": command, "cwd": str(args[2])}) + "\n")

sys.addaudithook(_audita_subprocess)
sys.exit(cba.main(sys.argv[4:]))
"""


def _231w_pone_enlace(repo: Path, motor: Path) -> None:
    """Escribe el enlace de destino de un mundo de prueba.

    Before: ``repo`` es el destino y ``motor`` uno de sus árboles candidatos.
    During: conserva el prefijo del destino y reemplaza solo ``motor_root``.
    After: el enlace queda listo para que el guard lo resuelva.
    """
    link = repo / ".agent" / "config" / "motor_destination_link.json"
    link.write_text(
        json.dumps({"ticket_prefix": "WOT", "motor_root": str(motor)}) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _231w_destino_receipt(ticket: str, *, sha: str | None, linea: int) -> str:
    """Devuelve un recibo de destino para demostrar que no usa el argumento.

    Before: ``ticket`` identifica la alta del destino.
    During: conserva la forma de un recibo válido sin declarar ``repo_motor``.
    After: devuelve el recibo que debe medirse en el repositorio del destino.
    """
    del sha, linea
    return primary_source_receipt(ticket)


def _231w_mundo(
    tmp_path: Path,
    *,
    altas: bool = True,
    revision_mode: str = "b",
    receipt_builder=None,
    tickets: tuple[str, ...] = ("WOT-2026-911a", "WOT-2026-912a"),
) -> dict[str, object]:
    """Crea dos worktrees del motor y un destino con altas controladas.

    Before: ``tmp_path`` es un directorio temporal vacío para un escenario.
    During: crea ``motor_a`` en main, ``motor_b`` en vuelo y altas con recibos
        que citan el commit seleccionado; el enlace queda inicialmente en A.
    After: devuelve rutas y SHA necesarios para lanzar el guard aislado.
    """
    motor_a = tmp_path / "motor_a"
    motor_a.mkdir()
    git(motor_a, "init", "-b", "main")
    source_a = motor_a / "motor_src" / "evidencia.md"
    source_a.parent.mkdir()
    source_a.write_text("cero\n", encoding="utf-8", newline="\n")
    git(motor_a, "add", "motor_src/evidencia.md")
    git(
        motor_a,
        "-c",
        "user.name=Builder 231w",
        "-c",
        "user.email=builder-231w@example.com",
        "commit",
        "-m",
        "evidencia base",
    )
    sha_a = git(motor_a, "rev-parse", "HEAD").strip()

    motor_b = tmp_path / "motor_b"
    git(motor_a, "worktree", "add", "-b", "vuelo", str(motor_b))
    source_b = motor_b / "motor_src" / "evidencia.md"
    source_b.write_text("linea uno\n", encoding="utf-8", newline="\n")
    git(motor_b, "add", "motor_src/evidencia.md")
    git(
        motor_b,
        "-c",
        "user.name=Builder 231w",
        "-c",
        "user.email=builder-231w@example.com",
        "commit",
        "-m",
        "evidencia vuelo",
    )
    sha_b = git(motor_b, "rev-parse", "HEAD").strip()
    revision = sha_b
    if revision_mode == "pending":
        tree = git(motor_b, "rev-parse", "HEAD^{tree}").strip()
        revision = git(
            motor_a,
            "-c",
            "user.name=Builder 231w",
            "-c",
            "user.email=builder-231w@example.com",
            "commit-tree",
            tree,
            "-p",
            sha_a,
            "-m",
            "pendiente",
        ).strip()

    destino = init_repo(tmp_path / "d")
    base = git(destino, "rev-parse", "HEAD").strip()
    _231w_pone_enlace(destino, motor_a)
    if altas:
        if receipt_builder is None:
            receipt_builder = _231u_receipt
        for ticket in tickets:
            ficha = _primary_trigger_ficha(
                receipt_builder(ticket, sha=revision, linea=1)
            )
            commit_alta_with_ficha(
                destino, row(ticket), f"alta {ticket}", ticket, ficha
            )
    head = git(destino, "rev-parse", "HEAD").strip()
    registro = tmp_path / "registro.jsonl"
    registro.write_text("", encoding="utf-8", newline="\n")
    return {
        "motor_a": motor_a,
        "motor_b": motor_b,
        "destino": destino,
        "base": base,
        "head": head,
        "sha_a": sha_a,
        "sha_b": sha_b,
        "revision": revision,
        "registro": registro,
        "tickets": tickets,
        "tmp_path": tmp_path,
    }


def _231w_entorno(tmp_path: Path) -> dict[str, str]:
    """Construye el entorno mínimo para un proceso del lanzador.

    Before: ``tmp_path`` es la raíz del mundo de prueba.
    During: copia el entorno del test y fija los límites de importación y Git.
    After: devuelve un entorno sin ``AGENT_PROJECT_ROOT`` ni bytecode.
    """
    env = os.environ.copy()
    env.pop("AGENT_PROJECT_ROOT", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    return env


def _231w_modo_args(mundo: dict[str, object], modo: str) -> list[str]:
    """Traduce el nombre de modo a argumentos del guard.

    Before: ``modo`` es uno de los tres modos contractuales.
    During: toma los extremos del destino creados por ``_231w_mundo``.
    After: devuelve los argumentos CLI correspondientes.
    """
    if modo == "defecto":
        return []
    if modo == "rango":
        return ["--base", str(mundo["base"]), "--head", str(mundo["head"])]
    if modo == "solo_head":
        return ["--head", str(mundo["head"])]
    raise ValueError(f"modo desconocido: {modo}")


def _231w_corre(
    mundo: dict[str, object], modo: str, *extra: str, codigo: str = _231W_LANZADOR
) -> tuple[int, str]:
    """Ejecuta el guard en un proceso aparte con los cortes del destino.

    Before: ``mundo`` contiene un destino y sus dos árboles del motor.
    During: invoca ``python -c`` con el lanzador y el modo solicitado.
    After: devuelve ``(returncode, stdout + stderr)`` en UTF-8 reemplazable.
    """
    tmp_path = mundo["tmp_path"]
    args = [
        sys.executable,
        "-X",
        "utf8",
        "-c",
        codigo,
        str(_REPO_ROOT),
        str(mundo["base"]),
        str(mundo["registro"]),
        "--git-root",
        str(mundo["destino"]),
        "--grandfather-cutoff-sha",
        str(mundo["head"]),
        *_231w_modo_args(mundo, modo),
        *extra,
    ]
    proc = subprocess.run(
        args,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_231w_entorno(tmp_path),
    )
    return proc.returncode, proc.stdout + proc.stderr


@pytest.mark.parametrize("modo", ["defecto", "rango"])
def test_231w_lanzador_hace_correr_el_control_de_citas(
    tmp_path: Path, modo: str
) -> None:
    """El lanzador aplica los cortes del mundo y el guion directo conserva el skip.

    Before: dos altas citan una revisión que solo es ancestro del worktree B.
    During: compara el proceso lanzado con la ejecución directa del guard.
    After: el lanzador mide PRIMARY_SOURCE_CHECK y el guion directo no lo aplica.
    """
    mundo = _231w_mundo(tmp_path)
    rc, salida = _231w_corre(mundo, modo)
    assert rc == 1, salida
    assert "PRIMARY_SOURCE_CHECK_NO_CONFORME" in salida
    assert "PRIMARY_SOURCE_CHECK no aplicado" not in salida

    direct_args = [
        sys.executable,
        "-X",
        "utf8",
        "-B",
        str(_REPO_ROOT / "scripts" / "check_backlog_admission.py"),
        "--git-root",
        str(mundo["destino"]),
        "--grandfather-cutoff-sha",
        str(mundo["head"]),
        *_231w_modo_args(mundo, modo),
    ]
    direct = subprocess.run(
        direct_args,
        cwd=mundo["tmp_path"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_231w_entorno(mundo["tmp_path"]),
    )
    assert direct.returncode == 0, direct.stdout + direct.stderr
    assert "PRIMARY_SOURCE_CHECK no aplicado" in direct.stdout + direct.stderr


@pytest.mark.parametrize(
    "nombre",
    ["PRIMARY_SOURCE_CUTOFF_SHA", "REVISION_MOTOR_CUTOFF_SHA", "LENSES_CUTOFF_SHA"],
)
def test_231w_lanzador_falla_si_falta_un_corte(tmp_path: Path, nombre: str) -> None:
    """El lanzador aborta si se elimina uno de los tres cortes.

    Before: el código importado declara los tres cortes contractuales.
    During: sustituye la marca de borrado por una eliminación concreta.
    After: devuelve 97 y nombra el corte ausente.
    """
    mundo = _231w_mundo(tmp_path)
    codigo = _231W_LANZADOR.replace("# BORRA", f"del cba.{nombre}")
    rc, salida = _231w_corre(mundo, "defecto", codigo=codigo)
    assert rc == 97, salida
    assert f"FALTA EL CORTE {nombre}" in salida


@pytest.mark.parametrize("modo", ["defecto", "rango", "solo_head"])
def test_231w_w01_la_ruta_dada_se_usa(tmp_path: Path, modo: str) -> None:
    """La ruta explícita cambia el árbol que mide el control de citas.

    Before: el enlace apunta a A y la revisión citada solo vive hacia B.
    During: ejecuta el modo sin argumento y luego con ``--motor-root B``.
    After: sin argumento falla por ascendencia y con B resulta conforme.
    """
    mundo = _231w_mundo(tmp_path)
    rc, salida = _231w_corre(mundo, modo)
    assert rc == 1, salida
    assert "no es ancestro" in salida
    rc, salida = _231w_corre(mundo, modo, "--motor-root", str(mundo["motor_b"]))
    assert rc == 0, salida
    assert "PRIMARY_SOURCE_CHECK_CONFORME" in salida


@pytest.mark.parametrize("modo", ["defecto", "rango"])
@pytest.mark.parametrize("enlace", ["a", "b"])
def test_231w_w02_sin_argumento_manda_el_enlace(
    tmp_path: Path, modo: str, enlace: str
) -> None:
    """Sin argumento, el enlace decide el árbol medido.

    Before: el mundo tiene A y B disponibles como worktrees.
    During: cambia el enlace y ejecuta el modo solicitado sin argumento.
    After: A falla por ascendencia y B queda conforme.
    """
    mundo = _231w_mundo(tmp_path)
    _231w_pone_enlace(
        mundo["destino"], mundo["motor_a"] if enlace == "a" else mundo["motor_b"]
    )
    rc, salida = _231w_corre(mundo, modo)
    assert rc == (1 if enlace == "a" else 0), salida
    assert ("no es ancestro" in salida) is (enlace == "a")
    assert ("PRIMARY_SOURCE_CHECK_CONFORME" in salida) is (enlace == "b")


def test_231w_w02_enlace_sin_git_sigue_en_rojo(tmp_path: Path) -> None:
    """Un enlace a una carpeta no Git no produce una medición verde.

    Before: el destino enlaza a una carpeta existente sin repositorio Git.
    During: el guard resuelve el enlace y trata de validar la cita.
    After: devuelve rc 1 y anota que el HEAD no es medible.
    """
    mundo = _231w_mundo(tmp_path)
    sin_git = tmp_path / "sin_git"
    sin_git.mkdir()
    _231w_pone_enlace(mundo["destino"], sin_git)
    rc, salida = _231w_corre(mundo, "defecto")
    assert rc == 1, salida
    assert "no existe en el motor" in salida
    assert "MOTOR MEDIDO:" in salida and "HEAD no medible" in salida


@pytest.mark.parametrize("modo", ["defecto", "rango"])
def test_231w_w03_la_ascendencia_se_exige(tmp_path: Path, modo: str) -> None:
    """Una revisión existente pero no ancestral sigue siendo un fallo.

    Before: las altas citan un commit paralelo creado con el árbol de B.
    During: mide explícitamente el worktree B.
    After: devuelve rc 1 por falta de ascendencia y nombra B.
    """
    mundo = _231w_mundo(tmp_path, revision_mode="pending")
    rc, salida = _231w_corre(mundo, modo, "--motor-root", str(mundo["motor_b"]))
    assert rc == 1, salida
    assert "no es ancestro" in salida
    assert str(mundo["motor_b"]) in salida


@pytest.mark.parametrize("modo", ["defecto", "rango"])
@pytest.mark.parametrize("caso", ["vacia", "inexistente", "sin_git", "subcarpeta"])
def test_231w_w04_ruta_mala_no_cae_al_enlace(
    tmp_path: Path, modo: str, caso: str
) -> None:
    """Una ruta inválida devuelve rc 2 antes de auditar el rango.

    Before: el enlace es válido en B, pero ``--motor-root`` contiene un error.
    During: selecciona vacío, inexistente, carpeta sin Git o subcarpeta.
    After: imprime la ruta y causa exactas, sin altas ni veredictos.
    """
    mundo = _231w_mundo(tmp_path)
    _231w_pone_enlace(mundo["destino"], mundo["motor_b"])
    sin_git = tmp_path / "ruta_sin_git"
    sin_git.mkdir()
    rutas = {
        "vacia": "",
        "inexistente": str(tmp_path / "no-existe"),
        "sin_git": str(sin_git),
        "subcarpeta": str(mundo["motor_b"] / "motor_src"),
    }
    rc, salida = _231w_corre(mundo, modo, "--motor-root", rutas[caso])
    assert rc == 2, salida
    assert repr(rutas[caso]) in salida
    causas = {
        "vacia": "ruta vacia",
        "inexistente": "no es una carpeta",
        "sin_git": "no es la raiz de un arbol de git",
        "subcarpeta": "no es la raiz de un arbol de git",
    }
    assert causas[caso] in salida
    assert "ALTA " not in salida and "VEREDICTO" not in salida


@pytest.mark.parametrize("modo", ["defecto", "rango"])
@pytest.mark.parametrize("caso", ["ajeno", "clon"])
def test_231w_w05_otro_repositorio_y_clon_se_rechazan(
    tmp_path: Path, modo: str, caso: str
) -> None:
    """Solo se acepta un worktree del repositorio del enlace.

    Before: el destino enlaza a A y B es su worktree válido.
    During: pasa un repositorio ajeno o un clon con el mismo commit de B.
    After: devuelve rc 2 porque el repositorio no lista el motor enlazado.
    """
    mundo = _231w_mundo(tmp_path)
    if caso == "ajeno":
        ruta = tmp_path / "ajeno"
        ruta.mkdir()
        git(ruta, "init", "-b", "main")
        (ruta / "ajeno.txt").write_text("ajeno\n", encoding="utf-8", newline="\n")
        git(ruta, "add", "ajeno.txt")
        git(
            ruta,
            "-c",
            "user.name=Builder 231w",
            "-c",
            "user.email=builder-231w@example.com",
            "commit",
            "-m",
            "ajeno",
        )
        clone_head = ""
    else:
        ruta = tmp_path / "clon"
        git(tmp_path, "clone", "-b", "vuelo", str(mundo["motor_a"]), str(ruta))
        clone_head = git(ruta, "rev-parse", "HEAD").strip()
    rc, salida = _231w_corre(mundo, modo, "--motor-root", str(ruta))
    assert rc == 2, salida
    assert "no incluye el motor_root del enlace" in salida
    if caso == "clon":
        assert clone_head == mundo["sha_b"]


@pytest.mark.parametrize("modo", ["defecto", "rango"])
@pytest.mark.parametrize("caso", ["ausente", "ilegible", "sin_motor_root"])
def test_231w_w06_sin_enlace_no_hay_con_que_comparar(
    tmp_path: Path, modo: str, caso: str
) -> None:
    """La ruta explícita exige un enlace legible con ``motor_root``.

    Before: el mundo tiene altas y B disponible, pero el enlace está ausente o roto.
    During: elimina el fichero o escribe JSON ilegible/incompleto.
    After: devuelve rc 2 con la causa del enlace y no audita.
    """
    mundo = _231w_mundo(tmp_path)
    link = mundo["destino"] / ".agent" / "config" / "motor_destination_link.json"
    if caso == "ausente":
        link.unlink()
    elif caso == "ilegible":
        link.write_text("{", encoding="utf-8", newline="\n")
    else:
        link.write_text('{"ticket_prefix": "WOT"}\n', encoding="utf-8", newline="\n")
    rc, salida = _231w_corre(mundo, modo, "--motor-root", str(mundo["motor_b"]))
    assert rc == 2, salida
    assert "no da un motor_root" in salida


@pytest.mark.parametrize("caso", ["rango_vacio", "defecto_vacio", "sin_origin"])
def test_231w_w07_ruta_mala_falla_sin_altas(tmp_path: Path, caso: str) -> None:
    """La ruta inválida se valida aunque el rango no tenga altas.

    Before: el destino no tiene commits de alta que auditar.
    During: hace vacío el rango explícito, el rango por defecto o su origin.
    After: devuelve rc 2 y no cae en un ``SKIP`` verde.
    """
    mundo = _231w_mundo(tmp_path, altas=False)
    if caso == "rango_vacio":
        extra = ("--base", str(mundo["head"]), "--head", str(mundo["head"]))
    elif caso == "defecto_vacio":
        git(mundo["destino"], "update-ref", "refs/remotes/origin/main", mundo["head"])
        extra = ()
    else:
        git(mundo["destino"], "update-ref", "-d", "refs/remotes/origin/main")
        extra = ()
    modo = "rango" if caso == "rango_vacio" else "defecto"
    rc, salida = _231w_corre(
        mundo, modo, "--motor-root", str(tmp_path / "no-existe"), *extra
    )
    assert rc == 2, salida
    assert "no es una carpeta" in salida
    assert "SKIP" not in salida


@pytest.mark.parametrize("modo", ["defecto", "rango"])
def test_231w_w08_no_se_abre_el_arbol_del_enlace(tmp_path: Path, modo: str) -> None:
    """Con B explícito, ninguna orden de Git usa el árbol A del enlace.

    Before: el enlace apunta a A y el argumento apunta a B.
    During: registra cada ``subprocess.Popen`` del proceso lanzado.
    After: el guard pasa y el registro solo nombra B entre los árboles del motor.
    """
    mundo = _231w_mundo(tmp_path)
    rc, salida = _231w_corre(mundo, modo, "--motor-root", str(mundo["motor_b"]))
    assert rc == 0, salida
    registro = [
        json.loads(line)
        for line in mundo["registro"].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any("motor_b" in json.dumps(item) for item in registro)
    assert not [item for item in registro if "motor_a" in json.dumps(item)]


@pytest.mark.parametrize("modo", ["defecto", "rango"])
def test_231w_w09_la_ruta_del_enlace_se_acepta(tmp_path: Path, modo: str) -> None:
    """El propio árbol enlazado es una ruta explícita válida.

    Before: el enlace apunta a A y la revisión solo es ancestral de B.
    During: compara la ejecución sin argumento con ``--motor-root A``.
    After: ambas fallan igual por ascendencia y publican las mismas líneas.
    """
    mundo = _231w_mundo(tmp_path)
    rc, sin = _231w_corre(mundo, modo)
    assert rc == 1, sin
    rc, con = _231w_corre(mundo, modo, "--motor-root", str(mundo["motor_a"]))
    assert rc == 1, con
    primary_sin = [line for line in sin.splitlines() if "PRIMARY_SOURCE_CHECK_" in line]
    assert len(primary_sin) == 2
    assert primary_sin == [
        line for line in con.splitlines() if "PRIMARY_SOURCE_CHECK_" in line
    ]


@pytest.mark.parametrize("modo", ["defecto", "rango"])
@pytest.mark.parametrize("caso", ["verde_sin", "rojo_sin", "verde_con", "rojo_con"])
def test_231w_w10_la_salida_dice_arbol_y_head(
    tmp_path: Path, modo: str, caso: str
) -> None:
    """La salida identifica exactamente el árbol, HEAD y origen medidos.

    Before: cada caso combina enlace y argumento para producir verde o rojo.
    During: ejecuta el modo solicitado y filtra las líneas ``MOTOR MEDIDO:``.
    After: hay exactamente una línea con el SHA de HEAD y origen esperado.
    """
    mundo = _231w_mundo(tmp_path)
    if caso == "verde_sin":
        _231w_pone_enlace(mundo["destino"], mundo["motor_b"])
        arbol, origen, esperado = mundo["motor_b"], "enlace", 0
    elif caso == "rojo_sin":
        arbol, origen, esperado = mundo["motor_a"], "enlace", 1
    elif caso == "verde_con":
        arbol, origen, esperado = mundo["motor_b"], "argumento", 0
    else:
        _231w_pone_enlace(mundo["destino"], mundo["motor_b"])
        arbol, origen, esperado = mundo["motor_a"], "argumento", 1
    extra = ("--motor-root", str(arbol)) if origen == "argumento" else ()
    rc, salida = _231w_corre(mundo, modo, *extra)
    assert rc == esperado, salida
    sha = git(arbol, "rev-parse", "HEAD").strip()
    medidas = [line for line in salida.splitlines() if line.startswith("MOTOR MEDIDO:")]
    assert medidas == [f"MOTOR MEDIDO: {arbol.resolve()} HEAD {sha} (origen: {origen})"]


@pytest.mark.parametrize(
    "opcion",
    ["--revalidate", "--check-ficha", "--check-tr-lenses", "--check-commit-local"],
)
def test_231w_w11_solo_vale_al_auditar_un_rango(tmp_path: Path, opcion: str) -> None:
    """La opción de motor explícita se limita a auditorías de rango.

    Before: B está disponible y el destino contiene una alta válida.
    During: combina ``--motor-root B`` con cada modo no-rango prohibido.
    After: argparse devuelve rc 2 con el mensaje contractual.
    """
    mundo = _231w_mundo(tmp_path)
    extra = [opcion]
    if opcion == "--check-ficha":
        extra.append(
            str(
                mundo["destino"]
                / ".agent"
                / "collaboration"
                / f"FICHA_{mundo['tickets'][0]}.md"
            )
        )
    rc, salida = _231w_corre(
        mundo, "defecto", "--motor-root", str(mundo["motor_b"]), *extra
    )
    assert rc == 2, salida
    assert "--motor-root solo vale" in salida


def test_231w_w12_alta_del_destino_no_usa_el_argumento(tmp_path: Path) -> None:
    """Una alta ``repo_destino`` ignora el árbol del motor explícito.

    Before: la única ficha tiene un recibo sin ``delivery_authority``.
    During: audita el rango pasando B mientras el enlace sigue en A.
    After: resulta conforme y no emite ``MOTOR MEDIDO:``.
    """
    mundo = _231w_mundo(
        tmp_path,
        receipt_builder=_231w_destino_receipt,
        tickets=("WOT-2026-913a",),
    )
    rc, salida = _231w_corre(mundo, "rango", "--motor-root", str(mundo["motor_b"]))
    assert rc == 0, salida
    assert "PRIMARY_SOURCE_CHECK_CONFORME" in salida
    assert "MOTOR MEDIDO:" not in salida


def test_231w_lo_que_publica_mide_el_enlace(tmp_path: Path, monkeypatch) -> None:
    """El camino de publicación conserva la medición por enlace.

    Before: los cortes se ajustan al mundo y no se inyectan recibos externos.
    During: ejecuta ``run_backlog_admission_check`` con A y después con B.
    After: A falla por ascendencia y B pasa, ambos con origen enlace.
    """
    mundo = _231w_mundo(tmp_path)
    monkeypatch.setattr(cba, "PRIMARY_SOURCE_CUTOFF_SHA", mundo["base"])
    monkeypatch.setattr(cba, "REVISION_MOTOR_CUTOFF_SHA", mundo["base"])
    monkeypatch.setattr(cba, "LENSES_CUTOFF_SHA", mundo["base"])
    monkeypatch.setattr(cba, "GRANDFATHER_CUTOFF_SHA_DEFAULT", mundo["head"])
    monkeypatch.delenv("BACKLOG_ADMISSION_RECIBO_FILES", raising=False)
    result = run_backlog_admission_check(mundo["destino"])
    assert result.passed is False, result.output
    assert "no es ancestro" in result.output
    assert "(origen: enlace)" in result.output
    _231w_pone_enlace(mundo["destino"], mundo["motor_b"])
    result = run_backlog_admission_check(mundo["destino"])
    assert result.passed is True, result.output
