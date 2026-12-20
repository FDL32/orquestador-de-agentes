"""Tests for the read-only INDEX.md versus flight-plan reconciliation."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from scripts.check_flight_plans_index import find_discrepancies, main


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_flight_plans_index.py"


def _fixture(tmp_path: Path, index: str | None = None) -> Path:
    """Create a deterministic flight-plan directory fixture."""
    root = tmp_path / "flight_plans"
    (root / "queued").mkdir(parents=True)
    (root / "in_flight").mkdir()
    if index is not None:
        (root / "INDEX.md").write_text(index, encoding="utf-8")
    return root


def _run_cli(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Execute the production CLI in a subprocess."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--flight-plans-dir", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_control_positive_vivo_with_queued_plan(tmp_path):
    root = _fixture(tmp_path, "| FP-20991231-control | ticket | **VIVO** |\n")
    (root / "queued" / "FP-20991231-control.json").write_text("{}\n")

    assert find_discrepancies(root) == []
    assert _run_cli(root).returncode == 0


def test_mutacion_dod_c_move_queued_to_done_and_restore(tmp_path):
    root = _fixture(tmp_path, "| FP-20991231-dod-c | ticket | **VIVO** |\n")
    queued = root / "queued" / "FP-20991231-dod-c.json"
    queued.write_text("{}\n")
    done = root / "done"
    done.mkdir()

    assert _run_cli(root).returncode == 0
    shutil.move(str(queued), str(done / queued.name))
    broken = _run_cli(root)
    assert broken.returncode == 1
    assert "vivo_sin_plan" in broken.stdout
    discrepancies = find_discrepancies(root)
    assert discrepancies[0].key == "FP-20991231-dod-c"
    assert discrepancies[0].index_line == 1
    shutil.move(str(done / queued.name), str(queued))
    assert _run_cli(root).returncode == 0


def test_supersede_last_row_wins(tmp_path):
    root = _fixture(
        tmp_path,
        "| FP-20991231-supersede | ticket | **VIVO** |\n"
        "| FP-20991231-supersede | ticket | **FLOWN** |\n",
    )
    assert _run_cli(root).returncode == 0


def test_vivo_in_prose_is_not_effective_vivo(tmp_path):
    root = _fixture(
        tmp_path,
        "| FP-20991231-prosa | ticket | **RETIRADO** (antes decia **VIVO**) |\n",
    )
    assert _run_cli(root).returncode == 0


def test_two_cell_row_with_vivo_text_is_not_effective_vivo(tmp_path):
    root = _fixture(tmp_path, "| FP-20991231-doscel | texto con VIVO\n")
    assert _run_cli(root).returncode == 0


def test_asterisk_suffix_normalizes_to_same_fp_id(tmp_path):
    root = _fixture(tmp_path, "| FP-20991231-sufijo (*) | ticket | **FLOWN** |\n")
    (root / "queued" / "FP-20991231-sufijo.json").write_text("{}\n")
    assert _run_cli(root).returncode == 0


def test_hash_suffix_truncates_fp_id_deterministically(tmp_path):
    root = _fixture(
        tmp_path,
        "| FP-20991231-truncada#G1-extra | ticket | **FLOWN** |\n",
    )
    (root / "queued" / "FP-20991231-truncada.json").write_text("{}\n")
    assert _run_cli(root).returncode == 0


def test_inverse_queued_plan_without_row_then_row_added(tmp_path):
    root = _fixture(tmp_path, "| FP-20991231-otro | ticket | **FLOWN** |\n")
    phantom = root / "queued" / "FP-20991231-fantasma.json"
    phantom.write_text("{}\n")
    broken = _run_cli(root)
    assert broken.returncode == 1
    assert "plan_sin_fila" in broken.stdout
    (root / "INDEX.md").write_text(
        "| FP-20991231-otro | ticket | **FLOWN** |\n"
        "| FP-20991231-fantasma | ticket | **FLOWN** |\n",
        encoding="utf-8",
    )
    assert _run_cli(root).returncode == 0


def test_hidden_claim_is_ignored(tmp_path):
    root = _fixture(tmp_path, "| FP-20991231-visible | ticket | **FLOWN** |\n")
    (root / "queued" / ".claim-design.json").write_text("{}\n")
    assert _run_cli(root).returncode == 0


def test_index_absent_with_and_without_queued_plans(tmp_path):
    with_plan = _fixture(tmp_path / "with-plan")
    (with_plan / "queued" / "FP-20991231-no-index.json").write_text("{}\n")
    broken = _run_cli(with_plan)
    assert broken.returncode == 1
    assert "index_ausente" in broken.stdout

    without_plan = _fixture(tmp_path / "without-plan")
    clean = _run_cli(without_plan)
    assert clean.returncode == 0
    assert (
        "[OK] sin INDEX.md ni planes en queued/ (nada que reconciliar)" in clean.stdout
    )


def test_cli_rc2_for_missing_directory(tmp_path):
    result = _run_cli(tmp_path / "does-not-exist")
    assert result.returncode == 2


def test_cli_json_has_ok_and_discrepancies(tmp_path):
    root = _fixture(tmp_path, "| FP-20991231-json | ticket | **VIVO** |\n")
    payload = json.loads(_run_cli(root, "--json").stdout)
    assert set(payload) == {"ok", "discrepancies"}
    assert payload["ok"] is False
    assert payload["discrepancies"][0]["kind"] == "vivo_sin_plan"


def test_main_returns_contract_status(tmp_path, capsys):
    root = _fixture(tmp_path, "| FP-20991231-main | ticket | **FLOWN** |\n")
    assert main(["--flight-plans-dir", str(root)]) == 0
    assert "[OK]" in capsys.readouterr().out


def test_cableado_is_static_and_closeout_call_is_present():
    source = (
        Path(__file__).resolve().parents[2] / "scripts" / "prepush_check.py"
    ).read_text(encoding="utf-8")
    assert "from scripts.check_flight_plans_index import find_discrepancies" in source
    assert "def run_flight_plans_index_check(project_root: Path)" in source
    assert "results.append(run_flight_plans_index_check(project_root))" in source
