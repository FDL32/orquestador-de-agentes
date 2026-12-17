from __future__ import annotations

import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import check_loop_execution as cle


def test_historic_receipt_before_integration_is_grandfathered():
    verdict = cle.validate_level_receipt({"ts": "2026-11-22T23:59:59Z"})
    assert verdict["ok"] is True


def test_new_receipt_at_cutoff_without_marker_is_rejected():
    """Desde 2026-11-24 00:00 las rondas nuevas requieren marcador."""
    verdict = cle.validate_level_receipt({"ts": "2026-11-24T00:00:00Z"})
    assert verdict["ok"] is False


def _audit_level_row(**fields):
    row = {
        "event": "ronda",
        "ts": "2099-01-01T00:00:00+00:00",
        "nivel_gate_version": cle.LEVEL_GATE_VERSION,
        "nivel_max_uso": "medio",
        "nivel_clave": "medio",
        "peticion": None,
    }
    row.update(fields)
    return row


def _productive_verdict(tmp_path, row, commit):
    row = {
        "backend_key": "BA10",
        "challenge_nonce": "N-LEVEL",
        "commit_sha": commit,
        **row,
    }
    emitted = [
        {
            "ts": "2020-12-31T23:00:00+00:00",
            "issuer_role": "orchestrator",
            "issuer_backend_key": "BA99",
            "issued_before_ts": "2020-12-31T23:00:00+00:00",
            "commit_sha": commit,
            "loop_id": "L-LEVEL",
            "challenge_nonce": "N-LEVEL",
        }
    ]
    row["loop_id"] = "L-LEVEL"
    support = {
        "event": "ronda",
        "ts": row["ts"],
        "nivel_gate_version": cle.LEVEL_GATE_VERSION,
        "nivel_max_uso": "medio",
        "nivel_clave": "medio",
        "peticion": None,
        "backend_key": "BA11",
        "challenge_nonce": "N-LEVEL",
        "commit_sha": commit,
        "loop_id": "L-LEVEL",
    }
    ensemble = tmp_path / ".agent" / "runtime" / "ensemble"
    ensemble.mkdir(parents=True)
    (ensemble / "scorecard.jsonl").write_text(
        json.dumps(row) + "\n" + json.dumps(support) + "\n", encoding="utf-8"
    )
    (ensemble / "emitted_nonces.jsonl").write_text(
        json.dumps(emitted[0]) + "\n", encoding="utf-8"
    )
    return cle.audit(tmp_path, commit_shas=[commit], min_distinct=1)[0]


def test_productive_verdict_rejects_new_row_without_level_fields(tmp_path):
    """2099 es nueva respecto al corte y no puede heredarse como grandfather."""
    verdict = _productive_verdict(
        tmp_path, {"event": "ronda", "ts": "2099-01-01T00:00:00+00:00"}, "a" * 40
    )
    assert verdict["ok"] is False
    assert verdict["level_failures"]


def test_productive_verdict_rejects_new_premium_without_request(tmp_path):
    """Una fila nueva premium sobre medio requiere una peticion verificable."""
    row = _audit_level_row(nivel_clave="premium", peticion=None)
    verdict = _productive_verdict(tmp_path, row, "b" * 40)
    assert verdict["ok"] is False
    assert len(verdict["level_failures"]) == 1
    assert verdict["level_failures"][0]["nivel_clave"] == "premium"


def test_productive_verdict_allows_grandfather_row_without_marker(tmp_path):
    """2026-11-22 es anterior al corte 2026-11-24 y conserva grandfather."""
    row = {"event": "ronda", "ts": "2026-11-22T23:59:59Z"}
    verdict = _productive_verdict(tmp_path, row, "c" * 40)
    assert verdict["ok"] is True
    assert "level_failures" not in verdict


def test_productive_verdict_allows_marked_row_within_maximum(tmp_path):
    """Una fila nueva marcada dentro del maximo no necesita peticion."""
    row = _audit_level_row()
    verdict = _productive_verdict(tmp_path, row, "d" * 40)
    assert verdict["ok"] is True
    assert "level_failures" not in verdict


def _git_repo_with_commit(tmp_path: Path) -> str:
    """Repo minimo cuyo sha real sirve a resolve_input_commit_sha (rc del CLI)."""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "im221c@test.invalid"], cwd=tmp_path, check=True
    )
    subprocess.run(["git", "config", "user.name", "IM-221c"], cwd=tmp_path, check=True)
    (tmp_path / "evidence.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "evidence.txt"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "fixture nivel"], cwd=tmp_path, check=True
    )
    sha = (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True
        )
        .stdout.decode()
        .strip()
    )
    return sha


def _write_level_fixture(tmp_path: Path, row: dict, commit: str) -> None:
    row = {
        "backend_key": "BA10",
        "challenge_nonce": "N-LEVEL",
        "commit_sha": commit,
        **row,
    }
    row["loop_id"] = "L-LEVEL"
    support = {
        "event": "ronda",
        "ts": row["ts"],
        "nivel_gate_version": cle.LEVEL_GATE_VERSION,
        "nivel_max_uso": "medio",
        "nivel_clave": "medio",
        "peticion": None,
        "backend_key": "BA11",
        "challenge_nonce": "N-LEVEL",
        "commit_sha": commit,
        "loop_id": "L-LEVEL",
    }
    ensemble = tmp_path / ".agent" / "runtime" / "ensemble"
    ensemble.mkdir(parents=True, exist_ok=True)
    (ensemble / "scorecard.jsonl").write_text(
        json.dumps(row) + "\n" + json.dumps(support) + "\n", encoding="utf-8"
    )
    (ensemble / "emitted_nonces.jsonl").write_text(
        json.dumps(
            {
                "ts": "2020-12-31T23:00:00+00:00",
                "issuer_role": "orchestrator",
                "issuer_backend_key": "BA99",
                "issued_before_ts": "2020-12-31T23:00:00+00:00",
                "commit_sha": commit,
                "loop_id": "L-LEVEL",
                "challenge_nonce": "N-LEVEL",
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _cli_rc(tmp_path: Path, commit: str) -> int:
    return cle.main(
        [
            "--project-root",
            str(tmp_path),
            "--commit-sha",
            commit,
            "--min-distinct",
            "1",
        ]
    )


def test_productive_rc_same_day_before_cutoff_without_marker_passes(tmp_path):
    """CO-161 06:3x, sujeto a CO-160: ronda de 2026-11-23T21:00 sin marcador
    es grandfather -> rc 0 por el camino productivo del CLI (main mapea
    verdicts ok a rc y este corte es el PRIMER DIA COMPLETO posterior)."""
    sha = _git_repo_with_commit(tmp_path)
    _write_level_fixture(
        tmp_path, {"event": "ronda", "ts": "2026-11-23T21:00:00Z"}, sha
    )
    assert _cli_rc(tmp_path, sha) == 0


def test_productive_rc_at_cutoff_without_marker_fails(tmp_path):
    """CO-161 06:3x: una ronda sin marcador en 2026-11-24T00:00:00 da rc
    no cero por el camino productivo del CLI."""
    sha = _git_repo_with_commit(tmp_path)
    _write_level_fixture(
        tmp_path, {"event": "ronda", "ts": "2026-11-24T00:00:00Z"}, sha
    )
    assert _cli_rc(tmp_path, sha) != 0


def _coverage_config() -> dict:
    """Devuelve la configuracion minima de cobertura elegible para estos tests.

    Before: no se consulta la configuracion versionada del motor.
    During: declara BA03 y BA07 como dos claves elegibles para MANAGER_REVIEW.
    After: devuelve un dict apto para ``cle.audit(config=...)``.
    """
    keys = ("BA03", "BA07")
    return {
        "ensemble_registry": {
            "backend_keys": {
                key: {
                    "backend": "kilo",
                    "model": f"model-{key}",
                    "backend_version": None,
                    "status": "active",
                }
                for key in keys
            },
            "eligible_coverage": {
                "MANAGER_REVIEW:repo_motor": {
                    "backend_keys": list(keys),
                    "min_distinct": 2,
                    "policy": "declared",
                }
            },
        }
    }


def _coverage_emitted(commit: str, nonce: str = "N-COVERAGE") -> dict:
    """Construye el nonce emitido que acredita las rondas propias."""
    return {
        "ts": "2020-12-31T23:00:00+00:00",
        "issuer_role": "orchestrator",
        "issuer_backend_key": "BA99",
        "issued_before_ts": "2020-12-31T23:00:00+00:00",
        "commit_sha": commit,
        "loop_id": "L-COVERAGE",
        "challenge_nonce": nonce,
    }


def _coverage_row(
    commit: str,
    backend: str,
    *,
    marked: bool,
    nonce: str = "N-COVERAGE",
) -> dict:
    """Construye una ronda propia o ajena, marcada o sin autorizacion de nivel."""
    row = {
        "event": "ronda",
        "ts": "2099-01-01T00:00:00+00:00",
        "backend_key": backend,
        "challenge_nonce": nonce,
        "commit_sha": commit,
        "loop_id": "L-COVERAGE",
        "ticket": "WOT-2026-221g",
        "phase": "MANAGER_REVIEW",
    }
    if marked:
        row.update(_audit_level_row())
    return row


def _timeout_matrix_row(
    commit: str,
    backend: str,
    *,
    marked: bool = True,
    nonce: str = "N-TIMEOUT-MATRIX",
    failure_mode: str | None = None,
) -> dict:
    """Construye una ronda sustantiva o de timeout para la matriz i-01..i-04."""
    row = _coverage_row(commit, backend, marked=marked, nonce=nonce)
    if failure_mode is None:
        row.update({"output_chars": 40, "evidencia": "hallazgo sustantivo"})
    else:
        row.update({"failure_mode": failure_mode, "output_chars": 0})
    return row


def _patch_audit_inputs(monkeypatch, rows: list[dict], emitted: list[dict]) -> None:
    """Inyecta scorecard y nonces sin tocar el filesystem en tests de cobertura."""
    monkeypatch.setattr(cle, "_read_scorecard", lambda _root: (list(rows), "unused"))
    monkeypatch.setattr(cle, "read_emitted_nonces", lambda _root: list(emitted))


def test_i01_watchdog_timeout_does_not_veto_a_nonce_at_the_minimum():
    """i-01: dos lentes sustantivas sobreviven a un timeout de watchdog."""
    commit = "3" * 40
    emitted = [_coverage_emitted(commit, nonce="N-I01")]
    substantive_a = _timeout_matrix_row(commit, "BA256", nonce="N-I01")
    substantive_b = _timeout_matrix_row(commit, "BA273", nonce="N-I01")
    timeout = _timeout_matrix_row(
        commit,
        "BA259",
        marked=False,
        nonce="N-I01",
        failure_mode=f"{cle.TIMEOUT_FAILURE_PREFIX} watchdog vencido",
    )

    accepted = cle.audit_commit(
        [substantive_a, substantive_b, timeout],
        emitted,
        commit_sha=commit,
        min_distinct=2,
    )
    assert accepted["ok"] is True
    assert accepted["per_nonce"] == [
        {
            "nonce": "N-I01",
            "backends": ["BA256", "BA273"],
            "distinct": 2,
            "ok": True,
        }
    ]
    assert accepted.get("level_failures", []) == []

    incomplete = cle.audit_commit(
        [substantive_a, timeout],
        emitted,
        commit_sha=commit,
        min_distinct=2,
    )
    assert incomplete["ok"] is False
    assert incomplete["per_nonce"][0]["distinct"] == 1
    assert incomplete.get("level_failures", []) == []


def test_i02_internal_timeout_has_the_same_level_receipt_exemption():
    """i-02: el timeout interno usa el marcador productivo compartido."""
    commit = "4" * 40
    emitted = [_coverage_emitted(commit, nonce="N-I02")]
    substantive_a = _timeout_matrix_row(commit, "BA256", nonce="N-I02")
    substantive_b = _timeout_matrix_row(commit, "BA273", nonce="N-I02")
    internal_timeout = _timeout_matrix_row(
        commit,
        "BA259",
        marked=False,
        nonce="N-I02",
        failure_mode=f"RuntimeError: {cle.INTERNAL_TIMEOUT_MARKER} 300s",
    )

    accepted = cle.audit_commit(
        [substantive_a, substantive_b, internal_timeout],
        emitted,
        commit_sha=commit,
        min_distinct=2,
    )
    assert accepted["ok"] is True
    assert accepted["per_nonce"][0]["backends"] == ["BA256", "BA273"]
    assert accepted["per_nonce"][0]["distinct"] == 2
    assert accepted.get("level_failures", []) == []

    timeout_only = cle.audit_commit(
        [internal_timeout], emitted, commit_sha=commit, min_distinct=2
    )
    assert timeout_only["ok"] is False
    assert timeout_only["per_nonce"] == []
    assert timeout_only.get("level_failures", []) == []


def test_i03_completed_own_round_without_level_marker_still_blocks():
    """i-03: solo una ronda completada sin sello sigue fallando cerrado."""
    commit = "5" * 40
    emitted = [_coverage_emitted(commit, nonce="N-I03")]
    marked = _timeout_matrix_row(commit, "BA256", nonce="N-I03")
    unmarked = _timeout_matrix_row(commit, "BA256", marked=False, nonce="N-I03")

    accepted = cle.audit_commit([marked], emitted, commit_sha=commit, min_distinct=1)
    assert accepted["ok"] is True
    assert accepted.get("level_failures", []) == []

    rejected = cle.audit_commit([unmarked], emitted, commit_sha=commit, min_distinct=1)
    assert rejected["ok"] is False
    assert rejected["per_nonce"][0]["ok"] is True
    assert rejected["level_failures"] == [unmarked]


def test_i04_timeout_rows_cannot_bypass_the_execution_minimum():
    """i-04: cero o una lente sustantiva no alcanzan el minimo aunque no haya veto de nivel."""
    commit = "6" * 40
    emitted = [_coverage_emitted(commit, nonce="N-I04")]
    substantive = _timeout_matrix_row(commit, "BA256", nonce="N-I04")
    timeout = _timeout_matrix_row(
        commit,
        "BA259",
        marked=False,
        nonce="N-I04",
        failure_mode=f"{cle.TIMEOUT_FAILURE_PREFIX} watchdog vencido",
    )

    one_substantive = cle.audit_commit(
        [substantive, timeout], emitted, commit_sha=commit, min_distinct=2
    )
    assert one_substantive["ok"] is False
    assert one_substantive["per_nonce"][0]["distinct"] == 1
    assert one_substantive.get("level_failures", []) == []

    no_substantive = cle.audit_commit(
        [timeout], emitted, commit_sha=commit, min_distinct=2
    )
    assert no_substantive["ok"] is False
    assert no_substantive["per_nonce"] == []
    assert no_substantive.get("level_failures", []) == []


def test_legacy_audit_ignores_foreign_post_cutoff_rows_and_cli_passes(tmp_path):
    """g-01: las filas ajenas no bloquean el commit auditado en audit ni CLI."""
    sha = _git_repo_with_commit(tmp_path)
    _write_level_fixture(tmp_path, _audit_level_row(ts="2099-01-01T00:00:00Z"), sha)
    foreign = "e" * 40
    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    with scorecard.open("a", encoding="utf-8") as handle:
        for index in range(3):
            handle.write(
                json.dumps(
                    {
                        "event": "ronda",
                        "ts": f"2099-01-01T00:0{index}:00Z",
                        "backend_key": f"BA{20 + index}",
                        "challenge_nonce": f"N-FOREIGN-{index}",
                        "commit_sha": foreign,
                        "loop_id": "L-FOREIGN",
                    }
                )
                + "\n"
            )

    verdict = cle.audit(tmp_path, commit_shas=[sha], min_distinct=1)[0]
    assert verdict["ok"] is True
    assert _cli_rc(tmp_path, sha) == 0


def test_legacy_audit_still_rejects_own_unmarked_post_cutoff_row(tmp_path):
    """g-01 control: una fila nueva sin marcador del mismo commit sigue fallando."""
    sha = _git_repo_with_commit(tmp_path)
    _write_level_fixture(tmp_path, _audit_level_row(ts="2099-01-01T00:00:00Z"), sha)
    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    with scorecard.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "event": "ronda",
                    "ts": "2099-01-01T00:01:00Z",
                    "backend_key": "BA12",
                    "challenge_nonce": "N-LEVEL",
                    "commit_sha": sha,
                    "loop_id": "L-LEVEL",
                }
            )
            + "\n"
        )

    verdict = cle.audit(tmp_path, commit_shas=[sha], min_distinct=1)[0]
    assert verdict["ok"] is False
    assert _cli_rc(tmp_path, sha) != 0


def test_coverage_keeps_level_veto_and_ignores_foreign_failures(monkeypatch):
    """g-02: cobertura conserva el veto propio y no hereda fallos ajenos."""
    own = "a" * 40
    foreign = "f" * 40
    emitted = [_coverage_emitted(own)]
    own_bad = _coverage_row(own, "BA03", marked=False)
    own_good = _coverage_row(own, "BA07", marked=True)
    _patch_audit_inputs(monkeypatch, [own_bad, own_good], emitted)
    rejected = cle.audit(
        Path("dummy"),
        commit_shas=[own],
        phase="MANAGER_REVIEW",
        delivery_authority="repo_motor",
        config=_coverage_config(),
    )[0]
    assert rejected["ok"] is False
    assert rejected["level_failures"] == [own_bad]

    foreign_bad = _coverage_row(foreign, "BA99", marked=False, nonce="N-FOREIGN")
    own_good_b = _coverage_row(own, "BA03", marked=True)
    own_good_c = _coverage_row(own, "BA07", marked=True)
    _patch_audit_inputs(monkeypatch, [foreign_bad, own_good_b, own_good_c], emitted)
    accepted = cle.audit(
        Path("dummy"),
        commit_shas=[own],
        phase="MANAGER_REVIEW",
        delivery_authority="repo_motor",
        config=_coverage_config(),
    )[0]
    assert accepted["ok"] is True
    assert "level_failures" not in accepted


def test_level_failures_are_scoped_to_audited_commit():
    """i-05/g-03: solo la ronda completada propia bloquea el commit auditado."""
    own = "1" * 40
    foreign = "2" * 40
    emitted = [_coverage_emitted(own)]
    own_good = _coverage_row(own, "BA03", marked=True)
    foreign_bad = _coverage_row(foreign, "BA99", marked=False, nonce="N-FOREIGN")
    clean = cle.audit_commit(
        [foreign_bad, own_good], emitted, commit_sha=own, min_distinct=1
    )
    assert clean["ok"] is True
    assert "level_failures" not in clean

    own_bad = _coverage_row(own, "BA07", marked=False)
    failed = cle.audit_commit(
        [foreign_bad, own_good, own_bad], emitted, commit_sha=own, min_distinct=1
    )
    assert failed["ok"] is False
    assert failed["level_failures"] == [own_bad]
    assert all(row["commit_sha"] == own for row in failed["level_failures"])


def test_audit_does_not_write_scorecard_bytes(tmp_path):
    """i-05/g-04: audit y audit_commit mantienen scorecard y ledger de solo lectura."""
    sha = _git_repo_with_commit(tmp_path)
    _write_level_fixture(tmp_path, _audit_level_row(ts="2099-01-01T00:00:00Z"), sha)
    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    ledger = tmp_path / ".agent" / "runtime" / "ensemble" / "emitted_nonces.jsonl"
    before = scorecard.read_bytes()
    before_ledger = ledger.read_bytes()
    rows, _ = cle._read_scorecard(tmp_path)
    emitted = cle.read_emitted_nonces(tmp_path)
    direct = cle.audit_commit(rows, emitted, commit_sha=sha, min_distinct=1)
    assert direct["ok"] is True
    cle.audit(tmp_path, commit_shas=[sha], min_distinct=1)
    assert scorecard.read_bytes() == before
    assert ledger.read_bytes() == before_ledger
