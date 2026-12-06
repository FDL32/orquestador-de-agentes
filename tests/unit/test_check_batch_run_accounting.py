"""Tests for scripts/check_batch_run_accounting.py (WOT-2026-025k).

Contract under test: in a `batch_run_<ts>.json` from the autonomous batch,
`group_stop_reports` (GSR) must never reference a ticket ABSENT from the
`tickets{}` index. Origin (F1 2026-07-16): PREDICATE #3
(`contabilidad_completa`) self-declared PASS with an incomplete `tickets{}`;
an auditor re-deriving the universe solely from `tickets{}` would silently
lose GSR-only tickets -- a false green.

`tickets` may appear as a dict keyed by ticket-id, a list of
`{id, ...}` objects, or be entirely absent (empty universe).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _write_batch_run(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "batch_run_20260716-0900.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _v9_predicate_payload() -> dict:
    """Construye un informe v9 estricto con evidencia completa y coherente."""
    conditions = {
        "schema_valido": {"command": "validate_schema.py", "exit_code": 0},
        "dag_aciclico": {"command": "validate_dag.py", "exit_code": 0},
        "contabilidad_completa": {"command": "account.py", "exit_code": 0},
        "cierres_auditables": {
            "command": "audit_closures.py",
            "exit_code": 0,
            "audited_before": 10,
            "audited_after": 10,
        },
        "suite_final_verde": {
            "command": "pytest",
            "exit_code": 0,
            "tested_commit_sha": "a" * 40,
        },
        "auditor_emitido": "PENDING",
        "repos_codigo_limpios": {"command": "git_status.py", "exit_code": 0},
        "estado_operativo_destino_atribuible": {
            "command": "check_destination.py",
            "exit_code": 0,
        },
        "estado_operativo_valido": {"command": "validate_state.py", "exit_code": 0},
    }
    return {"tickets": {}, "group_stop_reports": [], "PREDICATE": conditions}


def _predicate_findings(tmp_path: Path, payload: dict) -> list[str]:
    from scripts.check_batch_run_accounting import check_predicate_evidence

    return check_predicate_evidence(_write_batch_run(tmp_path, payload))


def test_orphan_gsr_ticket_fails(tmp_path: Path) -> None:
    """GSR references a ticket absent from tickets{} (dict form) -> orphan detected."""
    from scripts.check_batch_run_accounting import check_batch_run_accounting

    payload = {
        "tickets": {
            "WOT-2026-021r": {"state": "closed"},
        },
        "group_stop_reports": [
            {"group": "G-X", "ticket": "WOT-2026-021r", "state": "closed"},
            {"group": "G-Y", "ticket": "WOT-2026-099z", "state": "frozen"},
        ],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    orphans = check_batch_run_accounting(batch_run)

    assert orphans == ["WOT-2026-099z"]


def test_complete_legitimate_batch_run_passes(tmp_path: Path) -> None:
    """Positive fixture: every GSR ticket is present in tickets{} -> no orphans.

    Guards against gate_false_positive_legitimate_input: a correct, complete
    batch_run must never be flagged.
    """
    from scripts.check_batch_run_accounting import check_batch_run_accounting

    payload = {
        "tickets": {
            "WOT-2026-021q": {"state": "frozen-with-GROUP_STOP_REPORT"},
            "WOT-2026-016r": {"state": "frozen-with-GROUP_STOP_REPORT"},
            "WOT-2026-022f": {"state": "closed"},
        },
        "group_stop_reports": [
            {"group": "G-A", "ticket": "WOT-2026-021q", "state": "frozen"},
            {"group": "G-B", "ticket": "WOT-2026-016r", "state": "frozen"},
        ],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    orphans = check_batch_run_accounting(batch_run)

    assert orphans == []


def test_tickets_as_list_form(tmp_path: Path) -> None:
    """tickets{} may be a list of {id, ...} objects instead of a dict."""
    from scripts.check_batch_run_accounting import check_batch_run_accounting

    payload = {
        "tickets": [
            {"id": "WOT-2026-021r", "state": "closed"},
            {"id": "WOT-2026-024g", "state": "closed"},
        ],
        "group_stop_reports": [
            {"group": "G-A", "ticket": "WOT-2026-021r", "state": "closed"},
        ],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    orphans = check_batch_run_accounting(batch_run)

    assert orphans == []


def test_tickets_as_list_form_detects_orphan(tmp_path: Path) -> None:
    """List form: an orphan GSR ticket is still detected."""
    from scripts.check_batch_run_accounting import check_batch_run_accounting

    payload = {
        "tickets": [
            {"id": "WOT-2026-021r", "state": "closed"},
        ],
        "group_stop_reports": [
            {"group": "G-A", "ticket": "WOT-2026-099z", "state": "frozen"},
        ],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    orphans = check_batch_run_accounting(batch_run)

    assert orphans == ["WOT-2026-099z"]


def test_tickets_absent_means_empty_universe(tmp_path: Path) -> None:
    """tickets{} entirely absent -> empty universe; any GSR ticket is orphan."""
    from scripts.check_batch_run_accounting import check_batch_run_accounting

    payload = {
        "group_stop_reports": [
            {"group": "G-A", "ticket": "WOT-2026-021r", "state": "frozen"},
        ],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    orphans = check_batch_run_accounting(batch_run)

    assert orphans == ["WOT-2026-021r"]


def test_no_group_stop_reports_is_trivially_clean(tmp_path: Path) -> None:
    """Absent group_stop_reports -> nothing to reconcile, no orphans."""
    from scripts.check_batch_run_accounting import check_batch_run_accounting

    payload = {"tickets": {"WOT-2026-021r": {"state": "closed"}}}
    batch_run = _write_batch_run(tmp_path, payload)

    orphans = check_batch_run_accounting(batch_run)

    assert orphans == []


def test_cli_exit_code_1_prints_orphans(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """CLI contract: orphan(s) present -> exit 1, orphan ticket name(s) printed."""
    from scripts.check_batch_run_accounting import main

    payload = {
        "tickets": {"WOT-2026-021r": {"state": "closed"}},
        "group_stop_reports": [
            {"group": "G-A", "ticket": "WOT-2026-099z", "state": "frozen"},
        ],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    rc = main([str(batch_run)])

    assert rc == 1
    captured = capsys.readouterr()
    assert "WOT-2026-099z" in captured.out


def test_cli_exit_code_0_when_complete(tmp_path: Path) -> None:
    """CLI contract: complete accounting -> exit 0."""
    from scripts.check_batch_run_accounting import main

    payload = {
        "tickets": {"WOT-2026-021r": {"state": "closed"}},
        "group_stop_reports": [
            {"group": "G-A", "ticket": "WOT-2026-021r", "state": "closed"},
        ],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    rc = main([str(batch_run)])

    assert rc == 0


def test_cli_accepts_dash_dash_file_flag(tmp_path: Path) -> None:
    """CLI also accepts --file as an alternative to the positional arg."""
    from scripts.check_batch_run_accounting import main

    payload = {
        "tickets": {"WOT-2026-021r": {"state": "closed"}},
        "group_stop_reports": [],
    }
    batch_run = _write_batch_run(tmp_path, payload)

    rc = main(["--file", str(batch_run)])

    assert rc == 0


def _write_flight_tree(
    tmp_path: Path, payload: dict, dag_stem: str | None = None
) -> Path:
    """Standard report tree: `<tmp>/orchestrator_pipeline/reports/` +
    `<tmp>/orchestrator_pipeline/flight_plans/` (empty unless dag_stem given)."""
    reports = tmp_path / "orchestrator_pipeline" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    flight_plans = tmp_path / "orchestrator_pipeline" / "flight_plans"
    flight_plans.mkdir(parents=True, exist_ok=True)
    if dag_stem is not None:
        (flight_plans / f"{dag_stem}.json").write_text(
            json.dumps({"name": dag_stem}), encoding="utf-8"
        )
    batch_run = reports / "batch_run_20260831-NAN-DAG.json"
    batch_run.write_text(json.dumps(payload), encoding="utf-8")
    return batch_run


def _claimed_fp_payload() -> dict:
    """WOT-2026-058t defect shape: FP- flight whose PREDICATE conditions 1/2
    claim `exit_code: 0` for validate_batch_dag.py."""
    return {
        "flight": "FP-20260831-NAN-DAG",
        "PREDICATE": {
            "schema_valido": {
                "command": "validate_batch_dag.py",
                "exit_code": 0,
                "note": "validated pre-execution by the flight plan",
            },
            "dag_aciclico": {
                "command": "validate_batch_dag.py",
                "exit_code": 0,
                "note": "validated pre-execution",
            },
        },
        "group_stop_reports": [],
    }


def test_missing_dag_for_claimed_fp_flight_fails(tmp_path: Path) -> None:
    """WOT-2026-058t mutation: conditions 1/2 claim exit 0 but no DAG-JSON is
    persisted for the FP- flight -> finding + CLI exit 1."""
    from scripts.check_batch_run_accounting import (
        check_flight_plan_persisted,
        main,
    )

    batch_run = _write_flight_tree(tmp_path, _claimed_fp_payload())

    findings = check_flight_plan_persisted(batch_run)
    rc = main([str(batch_run)])

    assert len(findings) == 1
    assert "FP-20260831-NAN-DAG" in findings[0]
    assert rc == 1


def test_claimed_fp_flight_with_persisted_dag_passes(tmp_path: Path) -> None:
    """WOT-2026-058t positive: the claim is VERIFIABLE because the DAG-JSON is
    on disk -> no finding, CLI exit 0."""
    from scripts.check_batch_run_accounting import (
        check_flight_plan_persisted,
        main,
    )

    batch_run = _write_flight_tree(
        tmp_path, _claimed_fp_payload(), dag_stem="FP-20260831-NAN-DAG"
    )

    findings = check_flight_plan_persisted(batch_run)
    rc = main([str(batch_run)])

    assert findings == []
    assert rc == 0


def test_fp_flight_without_claim_passes_even_without_dag(tmp_path: Path) -> None:
    """DoD sin-DAG remedy: conditions 1/2 emitted N/A (no exit_code 0) is a
    declared absence, not a verified claim -> no finding."""
    from scripts.check_batch_run_accounting import check_flight_plan_persisted

    payload = _claimed_fp_payload()
    payload["PREDICATE"]["schema_valido"]["exit_code"] = "N/A"
    payload["PREDICATE"]["dag_aciclico"]["exit_code"] = "N/A"
    batch_run = _write_flight_tree(tmp_path, payload)

    findings = check_flight_plan_persisted(batch_run)

    assert findings == []


def test_non_fp_flight_citing_success_is_left_alone(tmp_path: Path) -> None:
    """Legacy flights whose `flight` predates the FP- convention (descriptive
    text, G-xxxx ids) are not constrained: retroactively requiring a persisted
    plan from them would convert the historical corpus red (measured: 12 such
    reports in the destination)."""
    from scripts.check_batch_run_accounting import check_flight_plan_persisted

    payload = {
        "flight": "054-familia-barrera-prosa",
        "PREDICATE": {
            "schema_valido": {"command": "validate_batch_dag.py", "exit_code": 0},
            "dag_aciclico": {"command": "validate_batch_dag.py", "exit_code": 0},
        },
    }
    batch_run = _write_flight_tree(tmp_path, payload)

    findings = check_flight_plan_persisted(batch_run)

    assert findings == []


def test_report_without_flight_field_is_left_alone(tmp_path: Path) -> None:
    """Reports with no flight citation at all are not constrained by the
    flight-plan check (nothing to resolve against flight_plans/)."""
    from scripts.check_batch_run_accounting import check_flight_plan_persisted

    payload = {
        "PREDICATE": {
            "schema_valido": {"command": "validate_batch_dag.py", "exit_code": 0},
        },
    }
    batch_run = _write_flight_tree(tmp_path, payload)

    findings = check_flight_plan_persisted(batch_run)

    assert findings == []


def test_flight_in_start_context_isolation_is_resolved(tmp_path: Path) -> None:
    """The flight citation may live under start_context_isolation.flight."""
    from scripts.check_batch_run_accounting import check_flight_plan_persisted

    payload = _claimed_fp_payload()
    payload.pop("flight")
    payload["start_context_isolation"] = {"flight": "FP-20260831-NAN-DAG"}
    batch_run = _write_flight_tree(tmp_path, payload)

    findings = check_flight_plan_persisted(batch_run)

    assert len(findings) == 1
    assert "FP-20260831-NAN-DAG" in findings[0]


def test_parenthetical_flight_suffix_still_resolves_dag(tmp_path: Path) -> None:
    """Flight names with a '(VUELO ...)' annotation still resolve against the
    DAG stem (measured on batch_run_20260722_FP-20260722-027n-027o.json)."""
    from scripts.check_batch_run_accounting import check_flight_plan_persisted

    payload = _claimed_fp_payload()
    payload["flight"] = "FP-20260831-NAN-DAG (VUELO GARANTIAS DEL ENSEMBLE)"
    batch_run = _write_flight_tree(tmp_path, payload, dag_stem="FP-20260831-NAN-DAG")

    findings = check_flight_plan_persisted(batch_run)

    assert findings == []


# --- WOT-2026-066n: la AUSENCIA del batch_run, no solo su calidad -------------


def _write_receipt(reports: Path, name: str, flight: str, status: str = "RESOLVED"):
    (reports / f"start_context_isolation.{name}.json").write_text(
        json.dumps({"status": status, "flight": flight}), encoding="utf-8"
    )


def test_accredited_flight_without_batch_run_is_a_finding(tmp_path: Path) -> None:
    """El caso REAL que dejo WOT-2026-064a entregado pero NO auditable.

    Un receipt RESOLVED prueba que hubo vuelo; sin su `batch_run_*.json` la
    corrida no es auditable, porque ese fichero es INPUT FAIL-CLOSED del auditor
    hermano y este tiene PROHIBIDO reconstruirlo.

    Mutacion que debe matar este test: que `check_batch_run_emitted` vuelva a
    mirar solo los informes existentes (devolver [] sin cruzar los receipts).
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_receipt(reports, "WOT-2026-999z", "WOT-2026-999z")

    findings = check_batch_run_emitted(reports)

    assert len(findings) == 1, findings
    assert "WOT-2026-999z" in findings[0]
    assert "no es auditable" in findings[0]


def test_flight_with_its_batch_run_is_not_a_finding(tmp_path: Path) -> None:
    """CONTROL POSITIVO: el guard no puede sonar cuando el vuelo SI cumplio.

    Sin este control, un guard que devolviera un finding por CADA receipt
    pasaria el test de arriba y seria inutil.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_receipt(reports, "WOT-2026-999y", "WOT-2026-999y")
    (reports / "batch_run_WOT-2026-999y.json").write_text("{}", encoding="utf-8")

    assert check_batch_run_emitted(reports) == []


def test_pending_receipt_does_not_accredit_a_flight(tmp_path: Path) -> None:
    """Un receipt PENDING significa que el vuelo se PARO en el gate.

    Eso es el comportamiento correcto del contrato, no un vuelo sin salida:
    reportarlo convertiria una parada honesta en un hallazgo.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_receipt(reports, "WOT-2026-999x", "WOT-2026-999x", status="PENDING")

    assert check_batch_run_emitted(reports) == []


def test_unreadable_receipt_is_skipped_not_reported(tmp_path: Path) -> None:
    """Este guard mide AUSENCIA de batch_run, no integridad de receipts.

    Confundirlos convertiria un receipt roto en un falso hallazgo de "vuelo sin
    salida", que es un diagnostico distinto y con otro dueno.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "start_context_isolation.roto.json").write_text(
        "{no es json", encoding="utf-8"
    )

    assert check_batch_run_emitted(reports) == []


def test_missing_reports_dir_is_not_a_finding(tmp_path: Path) -> None:
    """Un destino sin reports/ no ha volado: no hay ausencia que reportar."""
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    assert check_batch_run_emitted(tmp_path / "no-existe") == []


# --- WOT-2026-066n: correlacion por IDENTIDAD, no por nombre de fichero -------


def test_report_declaring_its_flight_inside_is_not_a_false_absence(
    tmp_path: Path,
) -> None:
    """El informe EXISTE y declara su vuelo dentro; el nombre no lo contiene.

    Caso REAL del corpus (2026-09-07): el vuelo `20260810_G1` emitio
    `batch_run_20260810T004827.json`, cuyo nombre NO contiene el token del
    vuelo. La primera version de este guard lo acusaba de no haber emitido
    nada. Un guard de ausencia que acusa a quien SI cumplio produce fatiga de
    senal y acaba ignorandose.

    Mutacion que debe matar este test: volver a correlacionar solo por
    `glob(f"batch_run_*{flight}*.json")`.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "start_context_isolation.x.json").write_text(
        json.dumps({"status": "RESOLVED", "flight": "20260810_G1"}),
        encoding="utf-8",
    )
    (reports / "batch_run_20260810T004827.json").write_text(
        json.dumps({"flight": "20260810_G1"}), encoding="utf-8"
    )

    assert check_batch_run_emitted(reports) == []


def test_report_sharing_prompt_sha256_is_not_a_false_absence(
    tmp_path: Path,
) -> None:
    """Correlacion por identidad criptografica del prompt sellado.

    Caso REAL: `lote-A-20260805` no declara `flight` en su informe, pero el
    informe y el recibo comparten `prompt_sha256` byte a byte. Ese sha es un
    vinculo MAS fuerte que el nombre del fichero: prueba que ambos artefactos
    hablan del mismo prompt sellado.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    sha = "27feeff1f67790012904289d0dcac27a69a1d3d6823c60f1a8a170d2c0052cc4"
    (reports / "start_context_isolation.y.json").write_text(
        json.dumps(
            {"status": "RESOLVED", "flight": "lote-A-20260805", "prompt_sha256": sha}
        ),
        encoding="utf-8",
    )
    (reports / "batch_run_20260805-0220.json").write_text(
        json.dumps({"start_context_isolation": {"prompt_sha256": sha}}),
        encoding="utf-8",
    )

    assert check_batch_run_emitted(reports) == []


def test_absence_still_detected_when_no_criterion_matches(tmp_path: Path) -> None:
    """CONTROL DE NO-RELAJACION: la ausencia REAL sigue siendo hallazgo.

    Anadir dos vias de correlacion no puede convertir el guard en trivialmente
    verde. Aqui hay un informe ajeno --con otro vuelo y otro sha-- y el vuelo
    acreditado sigue sin el suyo.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "start_context_isolation.z.json").write_text(
        json.dumps(
            {"status": "RESOLVED", "flight": "WOT-2026-064a", "prompt_sha256": "aaaa"}
        ),
        encoding="utf-8",
    )
    (reports / "batch_run_otro.json").write_text(
        json.dumps(
            {
                "flight": "OTRO-VUELO",
                "start_context_isolation": {"prompt_sha256": "bbbb"},
            }
        ),
        encoding="utf-8",
    )

    findings = check_batch_run_emitted(reports)

    assert len(findings) == 1, findings
    assert "WOT-2026-064a" in findings[0]


def test_unreadable_report_does_not_mask_a_real_absence(tmp_path: Path) -> None:
    """Un informe ilegible no acredita a nadie.

    Si un informe corrupto contara como emision, bastaria un fichero roto para
    silenciar el guard entero.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "start_context_isolation.w.json").write_text(
        json.dumps({"status": "RESOLVED", "flight": "WOT-2026-064a"}), encoding="utf-8"
    )
    (reports / "batch_run_roto.json").write_text("{no es json", encoding="utf-8")

    assert len(check_batch_run_emitted(reports)) == 1


# --- WOT-2026-068j: per-flight directory layout for receipts -----------------


def _write_per_flight_receipt(
    reports: Path, flight: str, status: str = "RESOLVED", payload: dict | None = None
) -> Path:
    """Write a per-flight receipt: start_context_isolation/<flight>/receipt.json."""
    dir_path = reports / "start_context_isolation" / flight
    dir_path.mkdir(parents=True, exist_ok=True)
    data = payload or {"status": status, "flight": flight}
    receipt_path = dir_path / "receipt.json"
    receipt_path.write_text(json.dumps(data), encoding="utf-8")
    return receipt_path


def test_per_flight_receipt_is_detected_and_correlated(tmp_path: Path) -> None:
    """A per-flight RESOLVED receipt is correlated with its batch_run."""
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_per_flight_receipt(reports, "FP-20261011-FIGHT-ONE")
    (reports / "batch_run_FP-20261011-FIGHT-ONE.json").write_text(
        json.dumps({"flight": "FP-20261011-FIGHT-ONE"}), encoding="utf-8"
    )

    assert check_batch_run_emitted(reports) == []


def test_per_flight_receipt_without_batch_run_is_a_finding(tmp_path: Path) -> None:
    """A per-flight RESOLVED receipt without its batch_run is flagged."""
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_per_flight_receipt(reports, "FP-20261011-FIGHT-ONE")

    findings = check_batch_run_emitted(reports)

    assert len(findings) == 1
    assert "FP-20261011-FIGHT-ONE" in findings[0]


def test_two_per_flight_receipts_no_collision(tmp_path: Path) -> None:
    """Two consecutive flights in different per-flight dirs don't collide.

    The second flight's receipt must NOT modify the first flight's file.
    Each flight's batch_run must be independently correlated.
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_per_flight_receipt(reports, "FP-FLIGHT-A")
    _write_per_flight_receipt(reports, "FP-FLIGHT-B")
    (reports / "batch_run_FP-FLIGHT-A.json").write_text(
        json.dumps({"flight": "FP-FLIGHT-A"}), encoding="utf-8"
    )
    (reports / "batch_run_FP-FLIGHT-B.json").write_text(
        json.dumps({"flight": "FP-FLIGHT-B"}), encoding="utf-8"
    )

    # Both flights have their batch_run -> no findings
    assert check_batch_run_emitted(reports) == []


def test_per_flight_alien_receipt_detected_by_sha(tmp_path: Path) -> None:
    """A per-flight receipt whose prompt_sha256 does not match any batch_run
    is detected as absent (control negative).
    """
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_per_flight_receipt(
        reports,
        "FP-ALONE",
        payload={"status": "RESOLVED", "flight": "FP-ALONE", "prompt_sha256": "dead"},
    )
    # Another flight's batch_run with a different sha -> no correlation
    (reports / "batch_run_FP-OTHER.json").write_text(
        json.dumps({"start_context_isolation": {"prompt_sha256": "beef"}}),
        encoding="utf-8",
    )

    findings = check_batch_run_emitted(reports)

    assert len(findings) == 1
    assert "FP-ALONE" in findings[0]


def test_per_flight_pending_is_not_a_finding(tmp_path: Path) -> None:
    """A per-flight PENDING receipt is not a finding (vuelo parado en gate)."""
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    _write_per_flight_receipt(
        reports,
        "FP-PENDING",
        status="PENDING",
        payload={"status": "PENDING", "flight": "FP-PENDING"},
    )

    assert check_batch_run_emitted(reports) == []


def test_mixed_flat_and_per_flight_receipts_handled(tmp_path: Path) -> None:
    """Both legacy flat and new per-flight receipts are scanned together."""
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    # Legacy flat receipt
    _write_receipt(reports, "legacy-a", "LEGACY-FLIGHT-A")
    (reports / "batch_run_LEGACY-FLIGHT-A.json").write_text(
        json.dumps({"flight": "LEGACY-FLIGHT-A"}), encoding="utf-8"
    )
    # Per-flight receipt
    _write_per_flight_receipt(reports, "FP-NEW-B")
    (reports / "batch_run_FP-NEW-B.json").write_text(
        json.dumps({"flight": "FP-NEW-B"}), encoding="utf-8"
    )

    assert check_batch_run_emitted(reports) == []


def test_per_flight_unreadable_is_skipped(tmp_path: Path) -> None:
    """A corrupt per-flight receipt.json is skipped, not reported."""
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    dir_path = reports / "start_context_isolation" / "FP-BAD"
    dir_path.mkdir(parents=True, exist_ok=True)
    (dir_path / "receipt.json").write_text("{no es json", encoding="utf-8")

    assert check_batch_run_emitted(reports) == []


def test_per_flight_non_dict_payload_is_skipped(tmp_path: Path) -> None:
    """A per-flight receipt whose content is not a dict is skipped."""
    from scripts.check_batch_run_accounting import check_batch_run_emitted

    reports = tmp_path / "reports"
    reports.mkdir()
    dir_path = reports / "start_context_isolation" / "FP-BAD"
    dir_path.mkdir(parents=True, exist_ok=True)
    (dir_path / "receipt.json").write_text("[1, 2, 3]", encoding="utf-8")

    assert check_batch_run_emitted(reports) == []


def test_v9_all_evidence_passes(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    from scripts.check_batch_run_accounting import check_predicate_evidence, main

    batch_run = _write_batch_run(tmp_path, _v9_predicate_payload())

    assert check_predicate_evidence(batch_run) == []
    assert main([str(batch_run)]) == 0
    assert "PREDICATE evidence" not in capsys.readouterr().out


def test_v9_empty_command_fails(tmp_path: Path) -> None:
    from scripts.check_batch_run_accounting import main

    payload = _v9_predicate_payload()
    payload["PREDICATE"]["contabilidad_completa"]["command"] = ""
    batch_run = _write_batch_run(tmp_path, payload)

    findings = _predicate_findings(tmp_path, payload)

    assert any("contabilidad_completa" in finding for finding in findings)
    assert main([str(batch_run)]) == 1


def test_v9_missing_observed_value_fails(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["contabilidad_completa"].pop("exit_code")

    findings = _predicate_findings(tmp_path, payload)

    assert any("sin valor observado" in finding for finding in findings)


def test_v9_condition6_true_fails(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["auditor_emitido"] = "true"

    findings = _predicate_findings(tmp_path, payload)

    assert any("falso_verde" in finding for finding in findings)


def test_v9_condition6_dict_true_fails(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["auditor_emitido"] = {"verdict": "PASS"}

    findings = _predicate_findings(tmp_path, payload)

    assert any("falso_verde" in finding for finding in findings)


def test_v9_condition6_pending_passes(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()

    findings = _predicate_findings(tmp_path, payload)

    assert not any("auditor_emitido" in finding for finding in findings)


def test_v9_condition6_dict_pending_passes(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["auditor_emitido"] = {"cumple": "pending"}

    findings = _predicate_findings(tmp_path, payload)

    assert not any("auditor_emitido" in finding for finding in findings)


def test_v9_declarative_na_is_not_an_observed_value(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["contabilidad_completa"] = {
        "command": "account.py",
        "exit_code": "N/A",
    }

    findings = _predicate_findings(tmp_path, payload)

    assert any("sin valor observado" in finding for finding in findings)


def test_v9_declarative_text_is_not_observed(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["contabilidad_completa"] = {
        "command": "account.py",
        "exit_code": "todo verde",
    }

    findings = _predicate_findings(tmp_path, payload)

    assert any("sin valor observado" in finding for finding in findings)


def test_v9_string_counters_are_coerced(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["cierres_auditables"] = {
        "command": "audit.py",
        "audited_before": "10",
        "audited_after": "9",
    }

    findings = _predicate_findings(tmp_path, payload)

    assert any("audited_after < audited_before" in finding for finding in findings)


def test_v9_missing_counters_fails(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["cierres_auditables"] = {
        "command": "audit.py",
        "exit_code": 0,
    }

    findings = _predicate_findings(tmp_path, payload)

    assert any("sin audited_before/audited_after" in finding for finding in findings)


def test_v9_audited_after_lt_before_fails(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["cierres_auditables"]["audited_after"] = 9

    findings = _predicate_findings(tmp_path, payload)

    assert any("audited_after < audited_before" in finding for finding in findings)


def test_v9_tested_commit_sha_malformed_fails(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["suite_final_verde"]["tested_commit_sha"] = "zzz"

    findings = _predicate_findings(tmp_path, payload)

    assert any(
        "tested_commit_sha no tiene forma de sha" in finding for finding in findings
    )


def test_historical_old8_not_enforced(tmp_path: Path) -> None:
    from scripts.check_batch_run_accounting import main

    payload = {
        "tickets": {},
        "PREDICATE": {
            "7_arboles_limpios": {"command": ""},
            "8_estado_operativo_valido": {"command": ""},
        },
    }
    batch_run = _write_batch_run(tmp_path, payload)

    assert _predicate_findings(tmp_path, payload) == []
    assert main([str(batch_run)]) == 0


def test_v9_missing_condition_fails(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    del payload["PREDICATE"]["repos_codigo_limpios"]

    findings = _predicate_findings(tmp_path, payload)

    assert any(
        "repos_codigo_limpios" in finding and "ausente" in finding
        for finding in findings
    )


def test_v9_n_a_condition_requires_motivo(tmp_path: Path) -> None:
    payload = _v9_predicate_payload()
    payload["PREDICATE"]["schema_valido"] = {
        "cumple": "n/a",
        "motivo": "vuelo sin DAG",
    }
    assert _predicate_findings(tmp_path, payload) == []

    payload["PREDICATE"]["schema_valido"].pop("motivo")
    findings = _predicate_findings(tmp_path, payload)

    assert any(
        "schema_valido" in finding and "motivo" in finding for finding in findings
    )


def test_accounting_includes_predicate_evidence(tmp_path: Path) -> None:
    from scripts.check_batch_run_accounting import check_batch_run_accounting

    payload = _v9_predicate_payload()
    payload["PREDICATE"]["contabilidad_completa"]["command"] = ""

    findings = check_batch_run_accounting(_write_batch_run(tmp_path, payload))

    assert any(item.startswith("[PREDICATE] ") for item in findings)
