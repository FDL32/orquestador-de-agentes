"""Tests for the route-loaded backlog queue checker.

Before: temporary backlog, registry, and ficha files provide all input data.
During: tests load the implementation by path and exercise each contract branch.
After: queue decisions, loader caching, FLT rules, and read-only behavior are
verified without touching live flight files.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from scripts import check_backlog_admission as cba


MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "flight" / "cola_apta.py"
)
ENCOLADA_TITLE = "Clean == ENCOLADA por orden del usuario"


def _load_cola():
    """Load the checker by path and cache its module in sys.modules.

    Before: the source path points to the new checker.
    During: reuse the canonical module name and cache entry.
    After: return the same module object on repeated loads.
    """
    name = "cola_apta"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _row(
    ticket,
    title="Clean",
    scope="scope",
    state="pending",
    depends="-",
    reactivation="-",
):
    """Build one row of the eight-column backlog table."""
    return (
        f"| High | {ticket} | {title} | {scope} | {state} | {depends} | test | "
        f"{reactivation} |"
    )


def _files_section(paths):
    """Build the exact FLT section understood by the contract."""
    return "## Files Likely Touched\n" + "\n".join(f"- {path}" for path in paths)


def _fixture(tmp_path, rows=None, sessions=None, ficha_paths=None, ficha_text=None):
    """Create isolated input files, returning their paths and ficha directory."""
    rows = rows or [_row("WOT-2026-100a")]
    sessions = sessions or []
    backlog = tmp_path / "backlog.md"
    backlog.write_text(
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )
    registry = tmp_path / "session_registry.json"
    registry.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
    fichas = tmp_path / "fichas"
    fichas.mkdir()
    if ficha_paths is not None:
        for ticket, paths in ficha_paths.items():
            (fichas / f"FICHA_WOT-2026-{ticket}.md").write_text(
                _files_section(paths), encoding="ascii"
            )
    if ficha_text is not None:
        (fichas / "FICHA_WOT-2026-100a.md").write_text(ficha_text, encoding="ascii")
    return backlog, registry, fichas


def test_determinismo_and_row_order(tmp_path):
    """Before: rows are ordered differently from their ticket names.

    During: call the checker twice with identical paths.
    After: both lists match and retain source row order.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path,
        rows=[_row("WOT-2026-100b"), _row("WOT-2026-100a")],
    )
    first = module.cola_apta(backlog, registry, fichas)
    second = module.cola_apta(backlog, registry, fichas)
    assert first == second
    assert [item["ticket"] for item in first] == ["WOT-2026-100b", "WOT-2026-100a"]


def test_wot389a_fila_sin_brief_es_lanzable(tmp_path):
    """a-01: una fila apta con FLT conocido no necesita brief para lanzarse."""
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path,
        sessions=[],
        ficha_paths={"100a": ["scripts/flight/cola_apta.py"]},
    )

    item = module.cola_apta(backlog, registry, fichas)[0]

    assert item["apta"] is True
    assert item["tiene_brief"] is False
    assert item["ready_con_brief"] is False
    assert item["lanzable"] is True


def test_wot389a_ready_con_brief_solo_cuenta_implantacion(tmp_path):
    """a-02: solo un brief IM, no TR/CO ni histórico, activa el dato informativo."""
    module = _load_cola()
    sessions = [
        {"ticket": "WOT-2026-100a", "role": "triaje", "brief": "TR brief"},
        {"ticket": "WOT-2026-100a", "role": "coordinacion", "brief": "CO brief"},
        {"ticket": "WOT-2026-100a", "role": "historica", "brief": "old brief"},
        {
            "ticket": "WOT-2026-100a",
            "role": "implantacion",
            "brief": "IM brief",
        },
    ]
    backlog, registry, fichas = _fixture(
        tmp_path,
        sessions=sessions,
        ficha_paths={"100a": ["scripts/flight/cola_apta.py"]},
    )

    item = module.cola_apta(backlog, registry, fichas)[0]

    assert item["tiene_brief"] is True
    assert item["ready_con_brief"] is True
    assert item["lanzable"] is True

    sessions.pop()
    registry.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
    item_without_im = module.cola_apta(backlog, registry, fichas)[0]
    assert item_without_im["tiene_brief"] is True
    assert item_without_im["ready_con_brief"] is False


def test_exclusion_retenida(tmp_path):
    """Before: the state is deferred.

    During: evaluate one candidate.
    After: retained is the exclusion reason.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", "[RETENIDA] old")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert (
        item["retenida"]
        and not item["apta"]
        and item["motivos_no_apta"] == ["retenida"]
    )


def test_exclusion_no_tomar(tmp_path):
    """Before: title starts with the no-take marker.

    During: evaluate the marker at the start of the cell.
    After: no_tomar excludes the row.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", "[NO TOMAR] old")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["no_tomar"] and item["motivos_no_apta"] == ["no_tomar"]


def test_exclusion_deferred_state_is_retenida(tmp_path):
    """Before: the row state is deferred and its cells have no marker.

    During: evaluate the state branch of D-1.
    After: deferred is retained and excluded for that reason.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", state="deferred")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["retenida"] and "retenida" in item["motivos_no_apta"]


def test_exclusion_reactivation_marker(tmp_path):
    """Before: Reactivation starts with the retained marker.

    During: evaluate the Reactivation disjunct of D-1.
    After: the row is retained and excluded.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", reactivation="RETENIDA until later")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["retenida"] and item["motivos_no_apta"] == ["retenida"]


def test_exclusion_no_tomar_scope(tmp_path):
    """Before: Scope starts with the no-take marker.

    During: evaluate the Scope disjunct of D-2.
    After: no_tomar excludes the row.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", scope="NO TOMAR this row")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["no_tomar"] and item["motivos_no_apta"] == ["no_tomar"]


def test_markers_in_middle_do_not_exclude(tmp_path):
    """Before: retained and no-take words occur only inside cells.

    During: evaluate the marker predicates at their cell starts.
    After: neither marker excludes the pending row.
    """
    module = _load_cola()
    row = _row(
        "WOT-2026-100a",
        title="A RETENIDA note",
        scope="A NO TOMAR note",
        reactivation="A RETENIDA note",
    )
    backlog, registry, fichas = _fixture(tmp_path, rows=[row])
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert not item["retenida"] and not item["no_tomar"] and item["apta"]


def test_exclusion_diseno_primero(tmp_path):
    """Before: both supported design-first spellings are present.

    During: evaluate each row independently.
    After: both rows carry only the design-first exclusion.
    """
    module = _load_cola()
    rows = [
        _row("WOT-2026-100a", "[DISENO_PRIMERO] a"),
        _row("WOT-2026-100b", "DISENO_PRIMERO b"),
    ]
    backlog, registry, fichas = _fixture(tmp_path, rows=rows)
    items = module.cola_apta(backlog, registry, fichas)
    assert all(item["motivos_no_apta"] == ["diseno_primero"] for item in items)


def test_exclusion_dependencia_abierta(tmp_path):
    """Before: a dependency has a live backlog row.

    During: parse the dependency and resolve it against the table.
    After: the dependency is reported open and excludes the candidate.
    """
    module = _load_cola()
    rows = [_row("WOT-2026-100a", depends="WOT-2026-100b"), _row("WOT-2026-100b")]
    backlog, registry, fichas = _fixture(tmp_path, rows=rows)
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["dependencias_abiertas"] == ["WOT-2026-100b"]
    assert "dependencia_abierta" in item["motivos_no_apta"]


def test_dependency_with_dec_prefix_is_ignored(tmp_path):
    """Before: Depends on contains a decision-prefixed WOT identifier.

    During: apply the dependency regex boundary rule.
    After: the decision reference is not parsed and does not block the row.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", depends="DEC-WOT-2026-047b")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["dependencias"] == []
    assert item["dependencias_abiertas"] == [] and item["apta"]


def test_dependency_without_live_backlog_row_is_not_open(tmp_path):
    """Before: Depends on names an identifier absent from the live backlog.

    During: resolve parsed dependencies against current backlog ticket rows.
    After: the absent dependency is not open and the row remains apta.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", depends="WOT-2026-999z")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["dependencias"] == ["WOT-2026-999z"]
    assert item["dependencias_abiertas"] == [] and item["apta"]


def test_exclusion_flt_conflicto_and_parameter(tmp_path):
    """Before: only the explicit fichas_dir has an overlapping live IM FLT.

    During: pass that directory instead of the backlog parent.
    After: the candidate conflicts, proving the argument is not ignored.
    """
    module = _load_cola()
    session = {
        "code": "IM-1",
        "role": "implantacion",
        "slot": "200a",
        "status": "ACTIVA",
    }
    backlog, registry, fichas = _fixture(
        tmp_path,
        sessions=[session],
        ficha_paths={"200a": ["scripts/flight/cola_apta.py"]},
    )
    (tmp_path / "FICHA_WOT-2026-100a.md").write_text(
        _files_section(["other/module.py"]), encoding="ascii"
    )
    (fichas / "FICHA_WOT-2026-100a.md").write_text(
        _files_section(["scripts/flight/cola_apta.py"]), encoding="ascii"
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["flt_conflicto"] and "flt_conflicto" in item["motivos_no_apta"]


def test_flt_triaje_does_not_count_as_live_im(tmp_path):
    """Before: a triaje session is ACTIVA and its ficha overlaps the candidate.

    During: evaluate the role filter before reading live IM FLTs.
    After: the triaje is absent from im_vivos and the candidate remains apta.
    """
    module = _load_cola()
    session = {"code": "TR-1", "role": "triaje", "slot": "200a", "status": "ACTIVA"}
    paths = {
        "100a": ["scripts/flight/cola_apta.py"],
        "200a": ["scripts/flight/cola_apta.py"],
    }
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["im_vivos"] == []
    assert not item["flt_conflicto"] and item["apta"]


def test_flt_live_im_disjoint_keeps_candidate_apta(tmp_path):
    """Before: a live IM has a known FLT disjoint from the candidate.

    During: compare the candidate and live-IM route sets.
    After: the candidate remains apta with a known, non-conflicting FLT.
    """
    module = _load_cola()
    session = {
        "code": "IM-1",
        "role": "implantacion",
        "slot": "200a",
        "status": "ACTIVA",
    }
    paths = {"100a": ["candidate.py"], "200a": ["other.py"]}
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["flt_conocido"] and not item["flt_conflicto"] and item["apta"]


def test_live_im_long_slot_with_derived_ticket_keeps_disjoint_candidate_apta(
    tmp_path,
):
    """Before: an active IM uses a long slot without a ticket field.

    During: resolve its ficha from the unique ticket token in the slot.
    After: a disjoint candidate remains apta without a missing-ficha reason.
    """
    module = _load_cola()
    session = {
        "code": "IM-314",
        "role": "implantacion",
        "slot": "implantador-200a",
        "threadId": "thread-314",
        "started": "2026-11-28T10:00:00+01:00",
        "status": "ACTIVA",
        "nota": "nota",
        "reporta_a": "manager",
        "brief": "brief.md",
        "launched_by": "launcher",
    }
    paths = {"100a": ["candidate.py"], "200a": ["other.py"]}
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["apta"] and item["motivos_no_apta"] == []


def test_live_im_long_slot_with_derived_ticket_reports_only_flt_conflict(
    tmp_path,
):
    """Before: an active IM uses a long slot without a ticket field.

    During: resolve its ficha and compare an overlapping candidate FLT.
    After: the only exclusion reason is flt_conflicto.
    """
    module = _load_cola()
    session = {
        "code": "IM-314",
        "role": "implantacion",
        "slot": "implantador-200a",
        "threadId": "thread-314",
        "started": "2026-11-28T10:00:00+01:00",
        "status": "ACTIVA",
        "nota": "nota",
        "reporta_a": "manager",
        "brief": "brief.md",
        "launched_by": "launcher",
    }
    paths = {"100a": ["shared.py"], "200a": ["shared.py"]}
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["motivos_no_apta"] == ["flt_conflicto"]


def test_session_ticket_field_precedes_slot_tokens(tmp_path):
    """Before: an active IM has a ticket field and a slot without a token.

    During: prefer the non-empty ticket field for ficha lookup.
    After: the candidate is apta with the matching ficha.
    """
    module = _load_cola()
    session = {
        "code": "IM-314",
        "role": "implantacion",
        "slot": "implantacion-v7",
        "ticket": "WOT-2026-200a",
        "threadId": "thread-314",
        "started": "2026-11-28T10:00:00+01:00",
        "status": "ACTIVA",
        "nota": "nota",
        "reporta_a": "manager",
        "brief": "brief.md",
        "launched_by": "launcher",
    }
    paths = {"100a": ["candidate.py"], "200a": ["other.py"]}
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["apta"]


def test_session_without_ticket_or_slot_token_fails_closed(tmp_path):
    """Before: an active IM slot contains no derivable ticket.

    During: evaluate the live IM ficha lookup.
    After: the candidate is excluded for a missing IM ficha.
    """
    module = _load_cola()
    session = {
        "code": "IM-314",
        "role": "implantacion",
        "slot": "implantacion-v7",
        "threadId": "thread-314",
        "started": "2026-11-28T10:00:00+01:00",
        "status": "ACTIVA",
        "nota": "nota",
        "reporta_a": "manager",
        "brief": "brief.md",
        "launched_by": "launcher",
    }
    paths = {"100a": ["candidate.py"], "200a": ["other.py"]}
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["motivos_no_apta"] == ["ficha_im_no_encontrada"]


def test_session_ticket_is_derived_from_brief_marker(tmp_path):
    """C4: BRIEF_IM<n>_<ticket>_ es una fuente válida de ticket."""
    module = _load_cola()
    session = {
        "code": "IM-314",
        "role": "implantacion",
        "slot": "implantacion-sin-ticket",
        "threadId": "thread-314",
        "started": "2026-11-28T10:00:00+00:00",
        "status": "ACTIVA",
        "brief": "BRIEF_IM1_WOT-2026-200a_revision.md",
    }
    paths = {"100a": ["candidate.py"], "200a": ["other.py"]}
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["apta"] and item["motivos_no_apta"] == []


def test_session_with_multiple_slot_tokens_fails_closed(tmp_path):
    """Before: an active IM slot contains two distinct ticket tokens.

    During: reject ambiguous ticket derivation.
    After: the candidate is excluded for a missing IM ficha.
    """
    module = _load_cola()
    session = {
        "code": "IM-314",
        "role": "implantacion",
        "slot": "revision-200a-300a",
        "threadId": "thread-314",
        "started": "2026-11-28T10:00:00+01:00",
        "status": "ACTIVA",
        "nota": "nota",
        "reporta_a": "manager",
        "brief": "brief.md",
        "launched_by": "launcher",
    }
    paths = {
        "100a": ["candidate.py"],
        "200a": ["other.py"],
        "300a": ["third.py"],
    }
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["motivos_no_apta"] == ["ficha_im_no_encontrada"]


def test_brief_uses_ticket_derived_from_long_slot(tmp_path):
    """Before: an asentada IM has a brief and a long slot.

    During: compare the derived session ticket with each backlog row.
    After: only the matching row reports tiene_brief.
    """
    module = _load_cola()
    rows = [_row("WOT-2026-100a"), _row("WOT-2026-100b")]
    session = {
        "code": "IM-315",
        "role": "implantacion",
        "slot": "implantador-100a",
        "threadId": "thread-315",
        "started": "2026-11-28T10:00:00+01:00",
        "status": "ASENTADA",
        "nota": "nota",
        "reporta_a": "manager",
        "brief": "brief.md",
        "launched_by": "launcher",
    }
    backlog, registry, fichas = _fixture(tmp_path, rows=rows, sessions=[session])
    items = module.cola_apta(backlog, registry, fichas)
    assert items[0]["tiene_brief"] and not items[1]["tiene_brief"]
    assert all(item["apta"] for item in items)


def test_live_im_short_slot_remains_compatible(tmp_path):
    """Before: an active IM uses the historical short slot form.

    During: resolve the ficha through the derived session ticket.
    After: the candidate remains apta with a known live-IM FLT.
    """
    module = _load_cola()
    session = {
        "code": "IM-314",
        "role": "implantacion",
        "slot": "200a",
        "threadId": "thread-314",
        "started": "2026-11-28T10:00:00+01:00",
        "status": "ACTIVA",
        "nota": "nota",
        "reporta_a": "manager",
        "brief": "brief.md",
        "launched_by": "launcher",
    }
    paths = {"100a": ["candidate.py"], "200a": ["other.py"]}
    backlog, registry, fichas = _fixture(
        tmp_path, sessions=[session], ficha_paths=paths
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["apta"] and item["flt_conocido"]


def test_flt_header_suffix_still_reads_routes(tmp_path):
    """Before: the candidate FLT heading has a parenthetical suffix.

    During: parse the heading by its normative prefix.
    After: its routes are known and an overlapping live IM conflicts.
    """
    module = _load_cola()
    session = {
        "code": "IM-1",
        "role": "implantacion",
        "slot": "200a",
        "status": "ACTIVA",
    }
    backlog, registry, fichas = _fixture(tmp_path, sessions=[session])
    suffix = "## 6 Files Likely Touched (T-A = WOT-2026-100a; owner)\n- shared.py\n"
    (fichas / "FICHA_WOT-2026-100a.md").write_text(suffix, encoding="ascii")
    (fichas / "FICHA_WOT-2026-200a.md").write_text(
        _files_section(["shared.py"]), encoding="ascii"
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["flt_conocido"] and item["flt_conflicto"]


def test_flt_header_numbered_with_dot_and_subnumber_is_recognized(tmp_path):
    """Before: ficha headings use dotted numeric and subnumeric prefixes.

    During: parse both headings through the route-section loader.
    After: both route sets are recognized.
    """
    module = _load_cola()
    dotted = tmp_path / "dotted.md"
    subnumbered = tmp_path / "subnumbered.md"
    dotted.write_text("## 4. Files Likely Touched\n- dotted.py\n", encoding="ascii")
    subnumbered.write_text(
        "### 4.1 Files Likely Touched\n- subnumbered.py\n", encoding="ascii"
    )
    assert module._flt(dotted) == {"dotted.py"}
    assert module._flt(subnumbered) == {"subnumbered.py"}


def test_flt_header_legacy_numbered_forms_remain_recognized(tmp_path):
    """Before: existing FLT headings use plain and space-numbered forms.

    During: parse both legacy headings through the route-section loader.
    After: both route sets remain recognized.
    """
    module = _load_cola()
    plain = tmp_path / "plain.md"
    numbered = tmp_path / "numbered.md"
    plain.write_text("## Files Likely Touched\n- plain.py\n", encoding="ascii")
    numbered.write_text("## 4 Files Likely Touched\n- numbered.py\n", encoding="ascii")
    assert module._flt(plain) == {"plain.py"}
    assert module._flt(numbered) == {"numbered.py"}


def test_flt_prose_mention_does_not_open_section(tmp_path):
    """Before: a ficha mentions an FLT heading only inside prose.

    During: scan the ficha with the real section loader.
    After: the prose mention does not create an FLT route set.
    """
    module = _load_cola()
    ficha = tmp_path / "prose.md"
    ficha.write_text(
        "ver ## 4. Files Likely Touched en la ficha\n- shared.py\n",
        encoding="ascii",
    )
    assert module._flt(ficha) is None


def test_flt_candidate_dotted_header_conflicts_with_active_im(tmp_path):
    """Before: active IM and candidate fichas share a route with dotted FLTs.

    During: evaluate the candidate against the active implantacion session.
    After: the candidate has a known conflicting FLT without an unknown-IM reason.
    """
    module = _load_cola()
    session = {
        "code": "IM-1",
        "role": "implantacion",
        "slot": "200a",
        "status": "ACTIVA",
    }
    backlog, registry, fichas = _fixture(tmp_path, sessions=[session])
    (fichas / "FICHA_WOT-2026-100a.md").write_text(
        "## 4. Files Likely Touched\n- shared.py\n", encoding="ascii"
    )
    (fichas / "FICHA_WOT-2026-200a.md").write_text(
        "## 6. Files Likely Touched\n- shared.py\n", encoding="ascii"
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["flt_conocido"] and item["flt_conflicto"]
    assert "flt_im_desconocido" not in item["motivos_no_apta"]


def test_exclusion_estado_no_elegible(tmp_path):
    """Before: the candidate is blocked.

    During: apply the pending-only eligibility rule.
    After: state_no_elegible excludes the row.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, rows=[_row("WOT-2026-100a", state="blocked")]
    )
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert item["motivos_no_apta"] == ["estado_no_elegible"]


def test_brief_and_sin_brief_are_informative(tmp_path):
    """Before: one slot has a brief and another slot has none.

    During: evaluate both pending rows.
    After: brief status never changes apta.
    """
    module = _load_cola()
    rows = [_row("WOT-2026-100a"), _row("WOT-2026-100b")]
    sessions = [
        {
            "slot": "100a",
            "brief": "brief.md",
            "role": "implantacion",
            "status": "ASENTADA",
        }
    ]
    backlog, registry, fichas = _fixture(tmp_path, rows=rows, sessions=sessions)
    items = module.cola_apta(backlog, registry, fichas)
    assert items[0]["tiene_brief"] and items[0]["apta"]
    assert not items[1]["tiene_brief"] and items[1]["apta"]


def test_loader_uses_same_cached_module(tmp_path):
    """Before: the route loader has no cached module.

    During: load twice using the measured import pattern.
    After: both loads return the same module object.
    """
    sys.modules.pop("cola_apta", None)
    first = _load_cola()
    second = _load_cola()
    assert first is second
    assert callable(first.cola_apta)


def test_flt_unknown_is_visible_but_not_excluding(tmp_path):
    """Before: the candidate has no ficha FLT.

    During: evaluate the fail-open candidate rule.
    After: flt_desconocido is an aviso, not a blocking reason.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(tmp_path)
    item = module.cola_apta(backlog, registry, fichas)[0]
    assert not item["flt_conocido"]
    assert item["apta"] and item["avisos"] == ["flt_desconocido"]


def test_flt_im_missing_or_unknown_fails_closed(tmp_path):
    """Before: a live IM has either no ficha or an empty FLT section.

    During: evaluate both fail-closed cases.
    After: each case excludes with its precise diagnostic.
    """
    module = _load_cola()
    session = {
        "code": "IM-1",
        "role": "implantacion",
        "slot": "200a",
        "status": "ACTIVA",
    }
    backlog, registry, fichas = _fixture(tmp_path, sessions=[session])
    missing = module.cola_apta(backlog, registry, fichas)[0]
    assert "ficha_im_no_encontrada" in missing["motivos_no_apta"]
    (fichas / "FICHA_WOT-2026-200a.md").write_text("# No FLT\n", encoding="ascii")
    unknown = module.cola_apta(backlog, registry, fichas)[0]
    assert "flt_im_desconocido" in unknown["motivos_no_apta"]


def test_fuente_unica_ignores_non_flt_ficha_text(tmp_path):
    """Before: a ficha exists but only its non-FLT text changes.

    During: compare decisions before and after that edit.
    After: all output fields remain identical.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, ficha_text="# state pending brief fake\n"
    )
    before = module.cola_apta(backlog, registry, fichas)
    (fichas / "FICHA_WOT-2026-100a.md").write_text(
        "# state blocked brief changed\n", encoding="ascii"
    )
    after = module.cola_apta(backlog, registry, fichas)
    assert before == after


def test_hash_input_files_unchanged(tmp_path):
    """Before: input files have recorded hashes.

    During: invoke the checker repeatedly.
    After: both input hashes are unchanged.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(tmp_path)

    def digest(path):
        return hashlib.sha256(path.read_bytes()).digest()

    before = (digest(backlog), digest(registry))
    module.cola_apta(backlog, registry, fichas)
    module.cola_apta(backlog, registry, fichas)
    assert before == (digest(backlog), digest(registry))


def test_noncanonical_ticket_rows_are_preserved(tmp_path):
    """Before: data rows include noncanonical ticket identifiers.

    During: parse every data row without a ticket regex filter.
    After: all rows appear in their original order.
    """
    module = _load_cola()
    rows = [
        _row("DEC-WOT-2026-047b"),
        _row("WOT-2026-STATE-RECON-A"),
        _row("WOT-2026-STATE-RECON-B"),
    ]
    backlog, registry, fichas = _fixture(tmp_path, rows=rows)
    items = module.cola_apta(backlog, registry, fichas)
    assert [item["ticket"] for item in items] == [
        row.split("|")[2].strip() for row in rows
    ]


def test_separator_row_is_not_a_backlog_entry(tmp_path):
    """Before: the fixture contains the real Markdown separator row.

    During: parse the table with one separator and two data rows.
    After: only data rows are returned, in their original order.
    """
    module = _load_cola()
    rows = [_row("WOT-2026-100b"), _row("WOT-2026-100a")]
    backlog, registry, fichas = _fixture(tmp_path, rows=rows)
    items = module.cola_apta(backlog, registry, fichas)
    assert len(items) == len(rows)
    assert [item["ticket"] for item in items] == [
        "WOT-2026-100b",
        "WOT-2026-100a",
    ]


@pytest.mark.parametrize(
    "slot, brief",
    [
        ("implantacion-sin-ticket", "F/diseno/im1/BRIEF_IM1_200a_revision_v1.md"),
        ("im-200a", "F/diseno/im1/BRIEF_IM1_100a_antiguo_v1.md"),
    ],
)
def test_session_ticket_uses_real_brief_name_after_slot(tmp_path, slot, brief):
    """D5: nombre real del brief (ticket corto) y precedencia slot antes que brief."""
    module = _load_cola()
    session = {"slot": slot, "brief": brief}
    assert module._session_ticket(session) == "200a"


def test_session_ticket_without_letter_is_derived_from_brief():
    """D5: un ticket sin letra final tambien se deriva del nombre real del brief."""
    module = _load_cola()
    session = {"slot": "im-vuelo", "brief": "diseno/im/BRIEF_IM417_256_v1.md"}
    assert module._session_ticket(session) == "256"


def test_146p_p01_medida_im_y_no_medido(tmp_path):
    """Before: backlog, registry and ficha are readable.

    During: measure one IM-ready row with a conforming admission annotation.
    After: it counts, and removing the backlog makes the result NO_MEDIDO.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path,
        rows=[_row("WOT-2026-100a", title=ENCOLADA_TITLE)],
        sessions=[{"ticket": "WOT-2026-100a", "brief": "brief.md"}],
        ficha_text=_files_section(["scripts/flight/cola_apta.py"]),
    )
    cba.persistir_admision_recibo(fichas / "FICHA_WOT-2026-100a.md", "conforme", 0)
    module._IM_MEASURE_CACHE.clear()
    measured = module.medir_im(backlog, registry, fichas)
    assert measured == 1
    backlog.unlink()
    assert module.medir_im(backlog, registry, fichas) is None


def test_146p_p01_ficha_sin_anotacion_no_admite(tmp_path):
    """Before: an IM-ready row has a readable ficha with only its FLT.

    During: measure the admission header.
    After: the readable source yields zero admitted rows.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path,
        rows=[_row("WOT-2026-100a", title=ENCOLADA_TITLE)],
        sessions=[{"ticket": "WOT-2026-100a", "brief": "brief.md"}],
        ficha_text=_files_section(["scripts/flight/cola_apta.py"]),
    )
    module._IM_MEASURE_CACHE.clear()
    assert module.medir_im(backlog, registry, fichas) == 0


def test_146s_p02_cabecera_conforme_recibo_no_conforme(tmp_path):
    """A persisted non-conforming receipt overrides legacy header inference."""
    module = _load_cola()
    ficha_text = (
        "redactada_por: tr\n"
        "carril: E\n"
        "lente_1: x | APPROVE\n" + _files_section(["scripts/flight/cola_apta.py"])
    )
    backlog, registry, fichas = _fixture(
        tmp_path,
        rows=[_row("WOT-2026-100a", title=ENCOLADA_TITLE)],
        sessions=[{"ticket": "WOT-2026-100a", "brief": "brief.md"}],
        ficha_text=ficha_text,
    )
    ficha = fichas / "FICHA_WOT-2026-100a.md"
    cba.persistir_admision_recibo(ficha, "no_conforme", 1)
    module._IM_MEASURE_CACHE.clear()
    assert module.medir_im(backlog, registry, fichas) == 0
    cba.persistir_admision_recibo(ficha, "conforme", 0)
    module._IM_MEASURE_CACHE.clear()
    assert module.medir_im(backlog, registry, fichas) == 1


def test_146s_p03_huella_obsoleta_no_admite(tmp_path):
    """Changing the ficha body after emission invalidates its receipt."""
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path,
        rows=[_row("WOT-2026-100a", title=ENCOLADA_TITLE)],
        sessions=[{"ticket": "WOT-2026-100a", "brief": "brief.md"}],
        ficha_text=_files_section(["scripts/flight/cola_apta.py"]),
    )
    ficha = fichas / "FICHA_WOT-2026-100a.md"
    cba.persistir_admision_recibo(ficha, "conforme", 0)
    module._IM_MEASURE_CACHE.clear()
    assert module.medir_im(backlog, registry, fichas) == 1
    ficha.write_text(
        ficha.read_text(encoding="ascii") + "body changed\n", encoding="ascii"
    )
    module._IM_MEASURE_CACHE.clear()
    assert module.medir_im(backlog, registry, fichas) == 0


def test_146s_p04_anotacion_manual_no_pasa(tmp_path):
    """An invented header hash is rejected until the canonical helper emits it."""
    module = _load_cola()
    ficha_text = (
        "admision_recibo: veredicto=conforme rc=0 huella=000000000000\n"
        + _files_section(["scripts/flight/cola_apta.py"])
    )
    backlog, registry, fichas = _fixture(
        tmp_path,
        rows=[_row("WOT-2026-100a", title=ENCOLADA_TITLE)],
        sessions=[{"ticket": "WOT-2026-100a", "brief": "brief.md"}],
        ficha_text=ficha_text,
    )
    ficha = fichas / "FICHA_WOT-2026-100a.md"
    module._IM_MEASURE_CACHE.clear()
    assert module.medir_im(backlog, registry, fichas) == 0
    cba.persistir_admision_recibo(ficha, "conforme", 0)
    module._IM_MEASURE_CACHE.clear()
    assert module.medir_im(backlog, registry, fichas) == 1


def test_146p_p05_cache_por_sha(tmp_path, monkeypatch):
    """Before: one readable backlog is measured twice and then changed.

    During: observe calls to the real row parser across cache hits and SHA changes.
    After: the same SHA avoids recalculation and a new SHA invalidates the cache.
    """
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path, ficha_text=_files_section(["scripts/flight/cola_apta.py"])
    )
    module._IM_MEASURE_CACHE.clear()
    calls = []
    original = module._backlog_rows
    monkeypatch.setattr(
        module, "_backlog_rows", lambda path: (calls.append(path), original(path))[1]
    )
    assert module.medir_im(backlog, registry, fichas) == 0
    assert module.medir_im(backlog, registry, fichas) == 0
    assert len(calls) == 1
    key = (backlog.resolve(), registry.resolve())
    first = module._IM_MEASURE_CACHE[key]
    registry.write_text(registry.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert module.medir_im(backlog, registry, fichas) == 0
    second = module._IM_MEASURE_CACHE[key]
    assert len(calls) == 2
    assert first[1] != second[1]
    backlog.write_text(backlog.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert module.medir_im(backlog, registry, fichas) == 0
    third = module._IM_MEASURE_CACHE[key]
    assert len(calls) == 3
    assert second[0] != third[0]
    ficha = fichas / "FICHA_WOT-2026-100a.md"
    ficha.write_text(ficha.read_text(encoding="ascii") + "\n", encoding="ascii")
    assert module.medir_im(backlog, registry, fichas) == 0
    fourth = module._IM_MEASURE_CACHE[key]
    assert len(calls) == 4
    assert third[2] != fourth[2]


def _medir_184m(tmp_path, title, sessions):
    """Build and measure one admitted 184m row with a current receipt."""
    module = _load_cola()
    backlog, registry, fichas = _fixture(
        tmp_path,
        rows=[_row("WOT-2026-100a", title=title)],
        sessions=sessions,
        ficha_text=_files_section(["scripts/flight/cola_apta.py"]),
    )
    cba.persistir_admision_recibo(fichas / "FICHA_WOT-2026-100a.md", "conforme", 0)
    module._IM_MEASURE_CACHE.clear()
    return module.medir_im(backlog, registry, fichas)


def _sesion_184m(status, ticket="WOT-2026-100a", role="implantacion"):
    """Build a registry session carrying the required implementation brief."""
    return {"ticket": ticket, "role": role, "status": status, "brief": "brief.md"}


def test_184m_m01_encolada_nunca_lanzada_cuenta(tmp_path):
    """m-01 Before: an enqueued row has no sessions.

    During: measure the row with its current admission receipt.
    After: the never-launched row counts exactly once.
    """
    assert _medir_184m(tmp_path, ENCOLADA_TITLE, []) == 1


@pytest.mark.parametrize(
    "title, sessions, expected",
    [
        (
            "Admitida SIN encolar",
            [_sesion_184m("ASENTADA", role="triaje")],
            0,
        ),
        ("APLAZADA Y NO ENCOLADA por orden del usuario", [], 0),
    ],
    ids=["sin_encolar", "no_encolada"],
)
def test_184m_m02_sin_la_marca_no_cuenta(tmp_path, title, sessions, expected):
    """m-02 Before: the row lacks the exact enqueue marker.

    During: measure it with the supplied registry sessions.
    After: the unmarked row counts exactly as expected.
    """
    assert _medir_184m(tmp_path, title, sessions) == expected


@pytest.mark.parametrize(
    "status, extra, expected",
    [
        ("PAUSADA", {}, 0),
        ("ASENTADA: integrada", {}, 0),
        ("TERMINADA", {}, 0),
        (None, {"omit_status": True}, 0),
        ("PAUSADA", {"slot_only": True}, 0),
    ],
    ids=["pausada", "asentada", "terminada", "sin_estado", "por_slot"],
)
def test_184m_m03_con_implantacion_no_cuenta(tmp_path, status, extra, expected):
    """m-03 Before: an enqueued row has an implantation in the registry.

    During: measure each open, missing, or slot-derived implantation case.
    After: every existing implantation occupies the row and yields the expected count.
    """
    if extra.get("omit_status"):
        session = _sesion_184m("PAUSADA")
        del session["status"]
    elif extra.get("slot_only"):
        session = {"role": "implantacion", "slot": "100a", "status": status}
    else:
        session = _sesion_184m(status)
    assert _medir_184m(tmp_path, ENCOLADA_TITLE, [session]) == expected


@pytest.mark.parametrize(
    "status",
    ["CANCELADA", "Fallida: cupo", "FAILED", "PARADA", "RELEVADA"],
    ids=["cancelada", "fallida", "failed", "parada", "relevada"],
)
def test_184m_m04_acabada_sin_entregar_vuelve_a_contar(tmp_path, status):
    """m-04 Before: an enqueued row has a finished-without-delivery session.

    During: measure the row after its implantation status is classified.
    After: all permitted non-delivery endings let the row count once.
    """
    assert _medir_184m(tmp_path, ENCOLADA_TITLE, [_sesion_184m(status)]) == 1


@pytest.mark.parametrize(
    "sessions",
    [
        [_sesion_184m("PAUSADA"), _sesion_184m("CANCELADA")],
        [_sesion_184m("CANCELADA"), _sesion_184m("PAUSADA")],
    ],
    ids=["abierta_primero", "abierta_despues"],
)
def test_184m_m05_basta_una_abierta(tmp_path, sessions):
    """m-05 Before: the same ticket has one open and one ended implantation.

    During: measure both registry orders through the real queue path.
    After: the single open implantation keeps the count at zero.
    """
    assert _medir_184m(tmp_path, ENCOLADA_TITLE, sessions) == 0


@pytest.mark.parametrize(
    "sessions",
    [
        [_sesion_184m("PAUSADA", ticket="WOT-2026-200a")],
        [_sesion_184m("PAUSADA", role="triaje")],
    ],
    ids=["otro_ticket", "triaje_mismo"],
)
def test_184m_m06_solo_ese_ticket_y_ese_puesto(tmp_path, sessions):
    """m-06 Before: the open session differs by ticket or by role.

    During: measure the enqueued candidate against both registry variants.
    After: neither unrelated session blocks the candidate from counting.
    """
    assert _medir_184m(tmp_path, ENCOLADA_TITLE, sessions) == 1


def test_184m_m07_el_contrato_dice_la_marca():
    """m-07 Before: the real contract contains sections 6 and 7.

    During: search only section 6 with the implementation regular expression.
    After: exactly the contractual enqueue marker is found.
    """
    module = _load_cola()
    contract = (
        Path(__file__).resolve().parents[2]
        / ".agent"
        / "rules"
        / "common"
        / "backlog_ficha_contract.md"
    )
    text = contract.read_text(encoding="utf-8")
    assert text.count("\n## 6. ") == 1
    assert text.count("\n## 7. ") == 1
    section = text.split("\n## 6. ", 1)[1].split("\n## 7. ", 1)[0]
    match = module.ENCOLADA_RE.search(section)
    assert match is not None
    assert match.group(0) == "ENCOLADA por orden del usuario"
