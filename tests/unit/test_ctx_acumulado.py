"""Pruebas del medidor de contexto acumulado del vuelo WOT-2026-161b."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2] / "scripts" / "flight" / "ctx_acumulado.py"
SPEC = importlib.util.spec_from_file_location("ctx_acumulado", SOURCE)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("no se pudo cargar ctx_acumulado.py")
ctx_acumulado = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ctx_acumulado)


def _write_transcript(
    path: Path,
    first_user: str,
    usages: list[int],
    *,
    compact_at: int | None = None,
) -> None:
    """Before: recibe una ruta de transcript y usos simulados.

    During: escribe el primer mensaje, eventos de uso y una compactacion opcional.
    After: deja un JSONL legible por el CLI del medidor.
    """
    rows: list[dict[str, object]] = [
        {"type": "user", "message": {"content": first_user}}
    ]
    for index, input_tokens in enumerate(usages):
        if compact_at == index:
            rows.append(
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "compactMetadata": {"preTokens": 500_000},
                }
            )
        rows.append(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "usage": {
                        "input_tokens": input_tokens,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                },
            }
        )
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def _run(tmp_path: Path, capsys, *extra: str) -> tuple[int, str, str]:
    """Before: `tmp_path` contains zero or more transcripts.

    During: invokes the production CLI entry point with a required project and marker.
    After: returns rc, stdout and stderr from the in-process invocation.
    """
    rc = ctx_acumulado.main(
        [
            "--project-dir",
            str(tmp_path),
            "--marker",
            "Eres CO-9",
            *extra,
        ]
    )
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_rc0_when_current_context_is_below_prepare_threshold(
    tmp_path: Path, capsys
) -> None:
    """Before: one matching transcript has no compaction and low usage.

    During: measures the transcript with the default thresholds.
    After: returns rc 0 and reports the healthy state.
    """
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [1_000, 2_000])

    rc, stdout, _stderr = _run(tmp_path, capsys)

    assert rc == 0
    assert "ESTADO: OK" in stdout


def test_transcript_directo_no_exige_marker(tmp_path: Path, capsys) -> None:
    """a-01: una identidad ya resuelta mide la ruta concreta sin texto indicial."""
    path = tmp_path / "native-id.jsonl"
    _write_transcript(path, "RELEVO APLICADO", [12_345])

    rc = ctx_acumulado.main(["--transcript", str(path)])

    captured = capsys.readouterr()
    assert rc == 0
    assert "tramo=12345" in captured.out


def test_empty_marker_is_named_no_match_not_argparse_crash(
    tmp_path: Path, capsys
) -> None:
    _write_transcript(tmp_path / "a.jsonl", "otro texto", [1_000])

    rc = ctx_acumulado.main(["--project-dir", str(tmp_path), "--marker", ""])

    captured = capsys.readouterr()
    assert rc == 2
    assert "ningun transcript" in captured.err


def test_exact_context_boundaries_keep_prepare_and_hito_contract(
    tmp_path: Path, capsys
) -> None:
    """a-09: fija las cuatro fronteras exactas del relevo por tramo actual."""
    cases = (
        (399_999, ["--prepare-at", "400000"], 0, "ESTADO: OK"),
        (400_000, ["--prepare-at", "400000"], 3, "ESTADO: PREPARA"),
        (499_999, ["--hito", "500000"], 0, "ESTADO: OK"),
        (500_000, ["--hito", "500000"], 4, "ESTADO: CERRAR_Y_SALTAR"),
    )
    for index, (usage, options, expected_rc, expected_state) in enumerate(cases):
        transcript = tmp_path / f"boundary-{index}.jsonl"
        _write_transcript(transcript, "RELEVO APLICADO", [usage])

        rc = ctx_acumulado.main(["--transcript", str(transcript), *options])

        assert rc == expected_rc
        assert expected_state in capsys.readouterr().out


def test_rc3_when_current_context_reaches_prepare_threshold(
    tmp_path: Path, capsys
) -> None:
    """Before: the live assistant usage is exactly the prepare threshold.

    During: runs the normal measurement path.
    After: returns rc 3 and names PREPARA.
    """
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [380_000])

    rc, stdout, _stderr = _run(tmp_path, capsys, "--prepare-at", "380000")

    assert rc == 3
    assert "ESTADO: PREPARA" in stdout


def test_rc4_when_a_compaction_is_present(tmp_path: Path, capsys) -> None:
    """Before: one transcript contains a compact_boundary event.

    During: measures the matching transcript and evaluates the hard stop.
    After: returns rc 4 and reports CERRAR_Y_SALTAR.
    """
    _write_transcript(
        tmp_path / "a.jsonl", "Eres CO-9, x", [1_000, 2_000], compact_at=1
    )

    rc, stdout, _stderr = _run(tmp_path, capsys)

    assert rc == 4
    assert "ESTADO: CERRAR_Y_SALTAR" in stdout


def test_low_live_segment_is_not_hito_when_accumulated_usage_is_high(
    tmp_path: Path, capsys
) -> None:
    """Before: a prior segment is high but the live segment is below the limit.

    During: evaluates the hard limit against the live segment only.
    After: returns OK and still exposes both segment and accumulated values.
    """
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [300_000])
    _write_transcript(tmp_path / "b.jsonl", "Eres CO-9, y", [250_000])

    rc, stdout, _stderr = _run(tmp_path, capsys)

    assert rc == 0
    assert "ESTADO: OK" in stdout
    assert "tramo=" in stdout
    assert "acumulado=" in stdout


def test_api_error_zero_and_synthetic_usage_do_not_estimate_compaction(
    tmp_path: Path, capsys
) -> None:
    """Before: a valid usage is followed by synthetic/API-error zero usage.

    During: filters invalid usage before detecting an unmarked drop.
    After: no estimated compaction is reported and the live segment remains valid.
    """
    path = tmp_path / "a.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "message": {"content": "Eres CO-9"}}),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "usage": {"input_tokens": 400_000},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "isApiErrorMessage": True,
                        "message": {
                            "role": "assistant",
                            "content": "<synthetic>",
                            "usage": {"input_tokens": 0},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rc, stdout, _stderr = _run(tmp_path, capsys)

    assert rc == 0
    assert "compactaciones=0" in stdout
    assert "estimadas a" in stdout and " 0" in stdout


def test_rc2_when_no_transcript_matches_marker(tmp_path: Path, capsys) -> None:
    """Before: transcripts exist but their first user message has another marker.

    During: scans only the declared project directory and markers.
    After: returns rc 2 with a named diagnostic on stderr.
    """
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-8, x", [1_000])

    rc, _stdout, stderr = _run(tmp_path, capsys)

    assert rc == 2
    assert "ningun transcript" in stderr


def test_rc4_alert_uses_dynamic_module_only_in_dry_run(tmp_path: Path, capsys) -> None:
    """Before: rc 4 is caused by compaction and an isolated ops directory exists.

    During: asks the production code to load comms_alert dynamically in dry-run mode.
    After: the urgent alert is visible and the temporary directory has no ledger writes.
    """
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [1_000], compact_at=0)

    rc, stdout, stderr = _run(
        tmp_path,
        capsys,
        "--alert-ops-dir",
        str(ops_dir),
        "--alert-dry-run",
    )

    assert rc == 4
    assert stderr == ""
    assert "DRY-RUN notify" in stdout
    assert "URGENTE" in stdout
    assert not (ops_dir / "comms_ledger.jsonl").exists()


def test_prepare_is_disabled_without_explicit_flag(tmp_path: Path, capsys) -> None:
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [380_000])

    rc, stdout, _stderr = _run(tmp_path, capsys)

    assert rc == 0
    assert "ESTADO: OK" in stdout


def test_invalid_hito_and_prepare_at_are_named_errors(tmp_path: Path, capsys) -> None:
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [1_000])

    rc, _stdout, stderr = _run(tmp_path, capsys, "--hito", "0")
    assert rc == 2
    assert "hito" in stderr.lower()

    rc, _stdout, stderr = _run(tmp_path, capsys, "--prepare-at", "550000")
    assert rc == 2
    assert "prepare-at" in stderr.lower()


def test_empty_matching_transcript_is_rc5(tmp_path: Path, capsys) -> None:
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [])

    rc, _stdout, stderr = _run(tmp_path, capsys)

    assert rc == 5
    assert "vac" in stderr.lower()


def test_require_single_rejects_ambiguous_match(tmp_path: Path, capsys) -> None:
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [1_000])
    _write_transcript(tmp_path / "b.jsonl", "Eres CO-9, y", [1_000])

    rc, _stdout, stderr = _run(tmp_path, capsys, "--require-single")

    assert rc == 7
    assert "ambigu" in stderr.lower()


def test_marker_exact_does_not_match_longer_marker(tmp_path: Path, capsys) -> None:
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-277, x", [1_000])

    rc, _stdout, stderr = _run(
        tmp_path, capsys, "--marker-exact", "--marker", "Eres CO-27"
    )

    assert rc == 2
    assert "ningun transcript" in stderr


def test_invalid_non_final_line_is_rc6_but_truncated_final_line_is_ignored(
    tmp_path: Path, capsys
) -> None:
    path = tmp_path / "a.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"content": "Eres CO-9"}})
        + "\nnot-json\n",
        encoding="utf-8",
    )
    rc, _stdout, stderr = _run(tmp_path, capsys)
    assert rc == 6
    assert "ilegible" in stderr.lower()

    path.write_text(
        json.dumps({"type": "user", "message": {"content": "Eres CO-9"}})
        + '\n{"type":"assistant"',
        encoding="utf-8",
    )
    rc, _stdout, _stderr = _run(tmp_path, capsys)
    assert rc == 5


def test_failed_alert_overrides_hito_rc(tmp_path: Path, capsys, monkeypatch) -> None:
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [1_000], compact_at=0)
    monkeypatch.setattr(ctx_acumulado, "_emit_alert", lambda *args: 2)

    rc, _stdout, stderr = _run(tmp_path, capsys, "--alert-ops-dir", str(tmp_path))

    assert rc == 2
    assert "aviso" in stderr.lower()


def test_rc6_fail_closed_aunque_otro_transcript_case(tmp_path: Path, capsys) -> None:
    """m-03: un transcript corrupto presente da rc 6 aunque otro case el marcador."""
    _write_transcript(tmp_path / "a.jsonl", "Eres CO-9, x", [1_000])
    (tmp_path / "b.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "Eres CO-9, y"}})
        + "\n{invalida no final}\n"
        + json.dumps(
            {
                "type": "assistant",
                "message": {"role": "assistant", "usage": {"input_tokens": 5}},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    rc, _stdout, stderr = _run(tmp_path, capsys)

    assert rc == 6
    assert "ilegible o corrupto" in stderr
