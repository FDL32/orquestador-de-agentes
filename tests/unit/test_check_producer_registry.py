"""Pruebas TDD del registro de productores WOT-2026-239f."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from scripts.flight import check_producer_registry as cpr


ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / ".agent" / "config" / "producer_registry.yaml"


def _entry(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "ruta_o_patron": "out/*.json",
        "script_linea": "scripts/producer.py:1",
        "dueno": "builder",
        "clase": "efimero",
        "rotacion": {"herramienta_linea": "scripts/rotate.py:1", "parametro": "7 dias"},
    }
    value.update(changes)
    return value


def test_m01_m02_registry_has_documentation_and_sandboxes() -> None:
    data = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))
    routes = " ".join(str(item["ruta_o_patron"]) for item in data["productores"])
    assert "OPERACION_EN_CURSO" in routes and "LATIDO" in routes
    assert "sandbox" in routes.lower() or "clone" in routes.lower()
    assert all(
        item.get("dueno") and item.get("ticket_deuda")
        for item in data["productores"]
        if "document" in str(item["ruta_o_patron"]).lower()
        or "operacion" in str(item["ruta_o_patron"]).lower()
    )


def test_m03_m04_m05_m06_registry_covers_known_runtime_producers() -> None:
    data = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))
    routes = [str(item["ruta_o_patron"]) for item in data["productores"]]
    assert any(
        "start_ticket.py" in str(item["script_linea"]) for item in data["productores"]
    )
    assert any("run_history.jsonl" in route for route in routes)
    assert any("last-run" in route for route in routes)
    assert any("integration_receipts" in route for route in routes)
    close = next(
        item
        for item in data["productores"]
        if "pipeline_close" in str(item["ruta_o_patron"])
    )
    assert close.get("rotacion")


@pytest.mark.parametrize(
    "missing", ["ruta_o_patron", "script_linea", "dueno", "clase", "rotacion"]
)
def test_m07_missing_required_field_fails(tmp_path: Path, missing: str) -> None:
    value = _entry()
    value.pop(missing)
    assert cpr.validate_registry({"productores": [value]})
    assert any(
        missing in finding
        for finding in cpr.validate_registry({"productores": [value]})
    )


def test_m08_broken_citation_is_named_and_re_resolved(tmp_path: Path) -> None:
    source = tmp_path / "producer.py"
    source.write_text("write()\n", encoding="utf-8")
    registry = {
        "productores": [_entry(script_linea="producer.py:9", ruta_o_patron="out/*")]
    }
    findings = cpr.resolve_registry_citations(registry, tmp_path)
    assert any("producer.py:9" in item for item in findings)
    source.write_text("write()\n\n", encoding="utf-8")
    assert cpr.resolve_registry_citations(registry, tmp_path)


def test_m09_mutating_real_citation_fails(tmp_path: Path) -> None:
    source = tmp_path / "producer.py"
    source.write_text("write()\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "rotate.py").write_text("rotate()\n", encoding="utf-8")
    registry = {
        "productores": [_entry(script_linea="producer.py:1", ruta_o_patron="out/*")]
    }
    assert not cpr.resolve_registry_citations(registry, tmp_path)
    source.write_text("\nwrite()\n", encoding="utf-8")
    assert cpr.resolve_registry_citations(registry, tmp_path)


def test_m10_live_database_copy_fails_and_ro_read_passes(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("shutil.copy('statev2.sqlite', 'x')\n", encoding="utf-8")
    good = tmp_path / "good.py"
    good.write_text(
        "sqlite3.connect('statev2.sqlite', uri=True) # mode=ro\n", encoding="utf-8"
    )
    assert cpr.detect_live_database_copies([bad])
    assert not cpr.detect_live_database_copies([good])


def test_m11_unregistered_new_writer_is_blocking(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    script = scripts / "new_writer.py"
    script.write_text("Path('new-artifact.json').write_text('x')\n", encoding="utf-8")
    subprocess.run(["git", "add", "scripts/new_writer.py"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        cwd=tmp_path,
        check=True,
    )
    script.write_text("Path('new-artifact.json').write_text('y')\n", encoding="utf-8")
    findings = cpr.detect_new_producers(
        tmp_path, "HEAD", {"productores": []}, exclude=set()
    )
    assert findings


def test_m12_inventory_growth_is_warning_when_family_is_unknown(tmp_path: Path) -> None:
    before = {"roots": {"project": {"families": {"known": {"files": 1, "bytes": 1}}}}}
    after = {
        "roots": {
            "project": {
                "families": {
                    "known": {"files": 1, "bytes": 1},
                    "new": {"files": 2, "bytes": 2},
                }
            }
        }
    }
    warnings = cpr.compare_inventory_photos(before, after, {"known"})
    assert warnings and warnings[0].startswith("crecimiento")


def test_m13_verdict_blocks_only_blocking_causes() -> None:
    assert cpr.aggregate_verdict(["unowned producer"]) == ("FAIL", 1)
    assert cpr.aggregate_verdict(["growth warning"]) == ("GREEN", 0)


def test_m14_cli_is_read_only(tmp_path: Path) -> None:
    before = {
        p.relative_to(ROOT).as_posix(): p.stat().st_mtime_ns
        for p in ROOT.rglob("*")
        if p.is_file()
    }
    result = cpr.main(
        [
            "--project-root",
            str(tmp_path),
            "--motor-root",
            str(ROOT),
            "--pipeline",
            "readonly-test",
        ]
    )
    after = {
        p.relative_to(ROOT).as_posix(): p.stat().st_mtime_ns
        for p in ROOT.rglob("*")
        if p.is_file()
    }
    assert result in (0, 1)
    assert before == after


def test_m15_wired_via_declared_by_239d_without_this_ficha_touching_policy() -> None:
    policy_text = (ROOT / "scripts" / "guard_wiring_policy.yaml").read_text(
        encoding="utf-8"
    )
    assert "check_producer_registry" in policy_text
    assert "close_pipeline.py:758" in policy_text
    wiring = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_guard_wiring.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert wiring.returncode == 0, wiring.stdout + wiring.stderr
    assert "check_producer_registry" not in _unwired_block(wiring.stdout)


def _unwired_block(output: str) -> str:
    marker = "guard(s) that run NOWHERE and are NOT declared"
    if marker not in output:
        return ""
    return output.split(marker, 1)[1]


def test_m15_probe_from_239d_fails_when_l1_verdict_is_erased(tmp_path: Path) -> None:
    from scripts.flight import check_pipeline_close_receipt as receipt_checker

    sha = "a" * 40
    close_dir = tmp_path / ".agent" / "runtime" / "pipeline_close"
    close_dir.mkdir(parents=True)
    # Minutos explicitos que satisfacen SOLO la cadena real de _validate_phases
    # (K.finished < PS.finished < S.started < S.finished < PP.finished); L1 no
    # participa en esa cadena, por eso puede compartir ventana con K.
    windows = {
        "K": ("00", "01"),
        "L1": ("01", "02"),
        "PS": ("02", "03"),
        "S": ("04", "05"),
        "PP": ("06", "07"),
    }
    receipt = {
        "sha40": sha,
        "remote_sha": sha,
        "verdict": "PASS",
        "phases": {
            name: {
                "verdict": "GREEN",
                "started_at": f"2026-12-03T00:{start}:00Z",
                "finished_at": f"2026-12-03T00:{end}:00Z",
                "sha256": "x" * 10,
                "tested_sha": sha,
            }
            for name, (start, end) in windows.items()
        },
    }
    (close_dir / f"receipt_motor_{sha}.json").write_text(
        json.dumps(receipt), encoding="utf-8"
    )
    ok_result = receipt_checker.verify(tmp_path, sha, tmp_path)
    assert ok_result.ok, ok_result.reason

    del receipt["phases"]["L1"]["verdict"]
    (close_dir / f"receipt_motor_{sha}.json").write_text(
        json.dumps(receipt), encoding="utf-8"
    )
    broken_result = receipt_checker.verify(tmp_path, sha, tmp_path)
    assert not broken_result.ok
    assert "L1" in broken_result.reason


def test_m16_only_flt_paths_are_changed() -> None:
    result = subprocess.run(
        ["git", "diff", "--name-only", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    changed = set(result.stdout.splitlines())
    assert changed <= {
        "scripts/flight/check_producer_registry.py",
        ".agent/config/producer_registry.yaml",
        "tests/unit/test_check_producer_registry.py",
        "scripts/guard_denominator_policy.yaml",
    }


def test_m17_tr269_real_close_pipeline_run_aggregates_fail(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    motor = tmp_path / "motor"
    shutil.copytree(ROOT / "scripts", motor / "scripts")
    shutil.copytree(ROOT / ".agent" / "config", motor / ".agent" / "config")
    for name in (
        "check_retro_p13.py",
        "check_pipeline_residues.py",
        "check_presuite.py",
    ):
        path = motor / "scripts" / "flight" / name
        path.write_text("print('VERDICT: GREEN')\n", encoding="utf-8")
    (motor / "scripts" / "new_writer.py").write_text(
        "Path('unowned.json').write_text('x')\n", encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=motor, check=True)
    subprocess.run(["git", "add", "scripts", ".agent/config"], cwd=motor, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        cwd=motor,
        check=True,
    )
    (motor / "scripts" / "new_writer.py").write_text(
        "Path('unowned.json').write_text('y')\n", encoding="utf-8"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(motor / "scripts" / "flight" / "close_pipeline.py"),
            "--project-root",
            str(project),
            "--motor-root",
            str(motor),
            "--pipeline",
            "synthetic",
            "run",
        ],
        cwd=motor,
        capture_output=True,
        text=True,
        check=False,
    )
    state = json.loads(
        (project / ".agent/runtime/pipeline_close/synthetic/state.json").read_text(
            encoding="utf-8"
        )
    )
    assert result.returncode != 0
    assert state["phases"]["L1"]["verdict"] == "FAIL"
