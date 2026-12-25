"""Pruebas TDD del registro de productores WOT-2026-239f."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from scripts.flight import check_producer_registry as cpr


ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / ".agent" / "config" / "producer_registry.yaml"
_GIT_IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]


def _commit(repo: Path, message: str) -> None:
    subprocess.run(
        ["git", *_GIT_IDENTITY, "commit", "-qm", message], cwd=repo, check=True
    )


def _entry(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "ruta_o_patron": "out/*.json",
        "script_linea": "scripts/producer.py:1",
        "script_contiene": "write()",
        "dueno": "builder",
        "clase": "efimero",
        "rotacion": {
            "herramienta_linea": "scripts/rotate.py:1",
            "herramienta_contiene": "rotate()",
            "parametro": "7 dias",
        },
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


def test_m01_doc_family_without_script_cites_versioned_norm_with_tipo_sesion() -> None:
    """ENMIENDA CO-256: OPERACION_EN_CURSO/HANDOFF no tienen script, cita norma."""
    data = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))
    sesion_entries = [
        item for item in data["productores"] if item.get("tipo_productor") == "sesion"
    ]
    assert sesion_entries
    routes = " ".join(str(item["ruta_o_patron"]) for item in sesion_entries)
    assert "OPERACION_EN_CURSO" in routes and "HANDOFF" in routes
    for item in sesion_entries:
        assert item.get("ticket_deuda") and not item.get("rotacion")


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


def test_h2_tipo_productor_sesion_requires_ticket_deuda() -> None:
    value = _entry(tipo_productor="sesion")
    value.pop("rotacion")
    findings = cpr.validate_registry({"productores": [value]})
    assert any(
        "tipo_productor sesion exige ticket_deuda" in finding for finding in findings
    )


def test_m08_broken_citation_is_named_and_re_resolved(tmp_path: Path) -> None:
    source = tmp_path / "producer.py"
    source.write_text("other()\n", encoding="utf-8")
    registry = {
        "productores": [_entry(script_linea="producer.py:9", ruta_o_patron="out/*")]
    }
    registry["productores"][0].pop("rotacion")
    blocking, warnings = cpr.resolve_registry_citations(registry, tmp_path)
    assert blocking == [
        "cita rota productores[0].script_linea: producer.py:9 "
        "(ancla ausente del fichero)"
    ]
    assert warnings == []


def test_p29_1_unique_anchor_displacement_is_a_warning(tmp_path: Path) -> None:
    source = tmp_path / "producer.py"
    source.write_text("prefix()\nwrite()\n", encoding="utf-8")
    entry = _entry(script_linea="producer.py:1", ruta_o_patron="out/*")
    entry.pop("rotacion")
    blocking, warnings = cpr.resolve_registry_citations(
        {"productores": [entry]}, tmp_path
    )
    assert blocking == []
    assert warnings == [
        "cita desactualizada (informativa, no bloqueante) "
        "productores[0].script_linea: declarada en linea 1, ancla real en linea 2"
    ]


def test_p29_1_rotation_unique_anchor_displacement_is_a_warning(
    tmp_path: Path,
) -> None:
    (tmp_path / "producer.py").write_text("write()\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "rotate.py").write_text(
        "prefix()\nrotate()\n", encoding="utf-8"
    )
    entry = _entry(script_linea="producer.py:1", ruta_o_patron="out/*")
    entry["rotacion"]["herramienta_linea"] = "scripts/rotate.py:1"
    blocking, warnings = cpr.resolve_registry_citations(
        {"productores": [entry]}, tmp_path
    )
    assert blocking == []
    assert warnings == [
        "cita desactualizada (informativa, no bloqueante) "
        "productores[0].rotacion: declarada en linea 1, ancla real en linea 2"
    ]


def test_m09_mutating_real_citation_warns_and_missing_anchor_fails(
    tmp_path: Path,
) -> None:
    source = tmp_path / "producer.py"
    source.write_text("write()\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "rotate.py").write_text("rotate()\n", encoding="utf-8")
    registry = {
        "productores": [_entry(script_linea="producer.py:1", ruta_o_patron="out/*")]
    }
    blocking, warnings = cpr.resolve_registry_citations(registry, tmp_path)
    assert blocking == []
    assert warnings == []
    source.write_text("\nwrite()\n", encoding="utf-8")
    blocking, warnings = cpr.resolve_registry_citations(registry, tmp_path)
    assert blocking == []
    assert warnings == [
        "cita desactualizada (informativa, no bloqueante) "
        "productores[0].script_linea: declarada en linea 1, ancla real en linea 2"
    ]
    source.write_text("\nother()\n", encoding="utf-8")
    blocking, warnings = cpr.resolve_registry_citations(registry, tmp_path)
    assert blocking == [
        "cita rota productores[0].script_linea: producer.py:1 "
        "(ancla ausente del fichero)"
    ]
    assert warnings == []


def test_p29_3_ambiguous_anchor_without_declared_match_is_blocking(
    tmp_path: Path,
) -> None:
    source = tmp_path / "producer.py"
    source.write_text("\nwrite()\n\nwrite()\n", encoding="utf-8")
    entry = _entry(script_linea="producer.py:1", ruta_o_patron="out/*")
    entry.pop("rotacion")
    blocking, warnings = cpr.resolve_registry_citations(
        {"productores": [entry]}, tmp_path
    )
    assert blocking == [
        "cita ambigua productores[0].script_linea: producer.py:1 "
        "(ancla 'write()' aparece en lineas [2, 4]; declara un ancla mas especifica)"
    ]
    assert warnings == []


def test_p29_4_ambiguous_anchor_with_declared_match_stays_clean(
    tmp_path: Path,
) -> None:
    source = tmp_path / "producer.py"
    source.write_text("\nwrite()\n\nwrite()\n", encoding="utf-8")
    entry = _entry(script_linea="producer.py:2", ruta_o_patron="out/*")
    entry.pop("rotacion")
    blocking, warnings = cpr.resolve_registry_citations(
        {"productores": [entry]}, tmp_path
    )
    assert blocking == []
    assert warnings == []


def test_p29_out_of_range_missing_anchor_is_blocking(tmp_path: Path) -> None:
    source = tmp_path / "producer.py"
    source.write_text("other()\n", encoding="utf-8")
    entry = _entry(script_linea="producer.py:9", ruta_o_patron="out/*")
    entry.pop("rotacion")
    blocking, warnings = cpr.resolve_registry_citations(
        {"productores": [entry]}, tmp_path
    )
    assert blocking == [
        "cita rota productores[0].script_linea: producer.py:9 "
        "(ancla ausente del fichero)"
    ]
    assert warnings == []


def test_p29_empty_declared_line_missing_anchor_is_blocking(tmp_path: Path) -> None:
    source = tmp_path / "producer.py"
    source.write_text("\nother()\n", encoding="utf-8")
    entry = _entry(script_linea="producer.py:1", ruta_o_patron="out/*")
    entry.pop("rotacion")
    blocking, warnings = cpr.resolve_registry_citations(
        {"productores": [entry]}, tmp_path
    )
    assert blocking == [
        "cita rota productores[0].script_linea: producer.py:1 "
        "(ancla ausente del fichero)"
    ]
    assert warnings == []


def test_h2_missing_script_anchor_is_blocking(tmp_path: Path) -> None:
    """H2 (CO-256): ancla obligatoria tambien cuando la cita SI resuelve."""
    source = tmp_path / "producer.py"
    source.write_text("write()\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "rotate.py").write_text("rotate()\n", encoding="utf-8")
    entry = _entry(script_linea="producer.py:1", ruta_o_patron="out/*")
    entry["script_contiene"] = None
    registry = {"productores": [entry]}
    blocking, warnings = cpr.resolve_registry_citations(registry, tmp_path)
    assert blocking == ["cita sin ancla productores[0].script_linea: producer.py:1"]
    assert warnings == []


def test_h2_missing_rotation_anchor_is_blocking(tmp_path: Path) -> None:
    """H2 (CO-256): la cita de rotacion exige ancla igual que script_linea."""
    source = tmp_path / "producer.py"
    source.write_text("write()\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "rotate.py").write_text("rotate()\n", encoding="utf-8")
    entry = _entry(script_linea="producer.py:1", ruta_o_patron="out/*")
    entry["rotacion"] = {
        "herramienta_linea": "scripts/rotate.py:1",
        "parametro": "7 dias",
    }
    registry = {"productores": [entry]}
    blocking, warnings = cpr.resolve_registry_citations(registry, tmp_path)
    assert blocking == ["cita sin ancla productores[0].rotacion: scripts/rotate.py:1"]
    assert warnings == []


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
    (tmp_path / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    _commit(tmp_path, "base")
    script = scripts / "new_writer.py"
    script.write_text("Path('new-artifact.json').write_text('x')\n", encoding="utf-8")
    findings = cpr.detect_new_producers(
        tmp_path, "HEAD", {"productores": []}, exclude=set()
    )
    assert findings


def test_h1_modified_pre_existing_script_is_not_a_new_producer(tmp_path: Path) -> None:
    """H1 (CO-256): con --diff-filter=A, un script YA existente modificado no cuenta."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    script = scripts / "existing_writer.py"
    script.write_text("Path('x.json').write_text('a')\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "scripts/existing_writer.py"], cwd=tmp_path, check=True
    )
    _commit(tmp_path, "base")
    script.write_text("Path('x.json').write_text('b')\n", encoding="utf-8")
    findings = cpr.detect_new_producers(
        tmp_path, "HEAD", {"productores": []}, exclude=set()
    )
    assert not findings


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
    assert cpr.aggregate_verdict([]) == ("GREEN", 0)


def test_h5_blocking_message_containing_warning_word_still_blocks() -> None:
    """H5 (CO-256): aggregate_verdict ya no clasifica por subcadena del texto."""
    assert cpr.aggregate_verdict(
        ["productor nuevo sin registro: warning_handler.py"]
    ) == (
        "FAIL",
        1,
    )
    assert cpr.aggregate_verdict(["cita rota en modulo de crecimiento_disco.py:9"]) == (
        "FAIL",
        1,
    )


def _tree_snapshot(root: Path, relatives: list[str] | None = None) -> dict:
    """Foto de mtime y tamano bajo ``root``.

    Before: ``root`` existe; ``relatives`` limita la foto a esas rutas.
    During: sin ``relatives`` recorre todo el arbol, directorios incluidos.
    After: un alta, un borrado o una reescritura cambian el diccionario.
    """
    paths = (
        root.rglob("*")
        if relatives is None
        else (root / relative for relative in relatives)
    )
    photo = {}
    for path in paths:
        if path.is_file():
            stat = path.stat()
            photo[path.relative_to(root).as_posix()] = (stat.st_mtime_ns, stat.st_size)
        elif path.is_dir():
            photo[path.relative_to(root).as_posix()] = (0, 0)
    return photo


def _git_visible_snapshot(root: Path) -> dict:
    """Foto de los ficheros versionados y de los nuevos sin ignorar.

    Before: ``root`` es un arbol de trabajo git.
    During: lista con ``git ls-files``; no barre lo ignorado, donde la propia
    suite escribe mientras corre (WOT-2026-239x).
    After: devuelve la foto de esas rutas.
    """
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return _tree_snapshot(root, [item for item in listing.split("\0") if item])


def test_m14_cli_is_read_only(tmp_path: Path) -> None:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # Con la base resoluble la CLI recorre L1 entero en vez de salir en rc 2.
    state = tmp_path / ".agent/runtime/pipeline_close/readonly-test/state.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps({"remote_sha_by_repo": {"motor": head}}), encoding="utf-8"
    )
    motor_before = _git_visible_snapshot(ROOT)
    project_before = _tree_snapshot(tmp_path)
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
    assert result in (0, 1)
    assert "scripts/flight/check_producer_registry.py" in motor_before
    assert _git_visible_snapshot(ROOT) == motor_before
    assert _tree_snapshot(tmp_path) == project_before


def test_m14_snapshot_sees_writes_but_not_ignored_files(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("runtime/\n", encoding="utf-8")
    tracked = tmp_path / "tracked.txt"
    tracked.write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    _commit(tmp_path, "base")
    before = _git_visible_snapshot(tmp_path)

    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "log.txt").write_text("x", encoding="utf-8")
    assert _git_visible_snapshot(tmp_path) == before

    tracked.write_text("ab\n", encoding="utf-8")
    edited = _git_visible_snapshot(tmp_path)
    assert edited != before

    (tmp_path / "new.txt").write_text("n", encoding="utf-8")
    added = _git_visible_snapshot(tmp_path)
    assert added != edited

    tracked.unlink()
    assert _git_visible_snapshot(tmp_path) != added


_M15_ANCHOR = 'name="check_producer_registry.py"'
_M15_LINE_PATTERN = re.compile(r"close_pipeline\.py:(\d+)")


def _check_m15_anchor(root: Path, policy_path: Path) -> str | None:
    data = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    wired_via = data["wired_via"]["check_producer_registry"]
    matches = _M15_LINE_PATTERN.findall(wired_via)
    assert len(matches) == 1, (
        "wired_via.check_producer_registry debe contener exactamente una "
        "cita a close_pipeline.py"
    )
    declared_line = int(matches[0])
    blocking, warning = cpr._resolve_one(
        root,
        f"scripts/flight/close_pipeline.py:{declared_line}",
        "wired_via.check_producer_registry",
        _M15_ANCHOR,
    )
    assert blocking is None, blocking
    if warning:
        print(warning)
    return warning


def test_m15_wired_via_declared_by_239d_without_this_ficha_touching_policy() -> None:
    policy_text = (ROOT / "scripts" / "guard_wiring_policy.yaml").read_text(
        encoding="utf-8"
    )
    assert "check_producer_registry" in policy_text
    _check_m15_anchor(ROOT, ROOT / "scripts" / "guard_wiring_policy.yaml")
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


def test_p29_7_m15_unique_shift_prints_discrepancy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "wired_via:\n  check_producer_registry: >-\n"
        "    scripts/flight/close_pipeline.py:10\n",
        encoding="utf-8",
    )
    close_pipeline = tmp_path / "scripts" / "flight" / "close_pipeline.py"
    close_pipeline.parent.mkdir(parents=True)
    close_pipeline.write_text(f"prefix\n{_M15_ANCHOR}\n", encoding="utf-8")
    _check_m15_anchor(tmp_path, policy)
    output = capsys.readouterr().out
    assert "declarada en linea 10" in output
    assert "ancla real en linea 2" in output


def test_p29_8_m15_missing_anchor_is_blocking(tmp_path: Path) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "wired_via:\n  check_producer_registry: >-\n"
        "    scripts/flight/close_pipeline.py:7\n",
        encoding="utf-8",
    )
    close_pipeline = tmp_path / "scripts" / "flight" / "close_pipeline.py"
    close_pipeline.parent.mkdir(parents=True)
    close_pipeline.write_text("other_call()\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="ancla ausente"):
        _check_m15_anchor(tmp_path, policy)


def test_p29_3_m15_ambiguous_without_declared_match_is_blocking(tmp_path: Path) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "wired_via:\n  check_producer_registry: >-\n"
        "    scripts/flight/close_pipeline.py:9\n",
        encoding="utf-8",
    )
    close_pipeline = tmp_path / "scripts" / "flight" / "close_pipeline.py"
    close_pipeline.parent.mkdir(parents=True)
    close_pipeline.write_text(
        f"prefix\n{_M15_ANCHOR}\npadding\n{_M15_ANCHOR}\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="cita ambigua"):
        _check_m15_anchor(tmp_path, policy)


def test_p29_7_m15_helper_rejects_multiple_declared_line_matches(
    tmp_path: Path,
) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "wired_via:\n"
        "  check_producer_registry: >-\n"
        "    scripts/flight/close_pipeline.py:1 and "
        "scripts/flight/close_pipeline.py:2\n",
        encoding="utf-8",
    )
    close_pipeline = tmp_path / "scripts" / "flight" / "close_pipeline.py"
    close_pipeline.parent.mkdir(parents=True)
    close_pipeline.write_text(_M15_ANCHOR + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="exactamente una"):
        _check_m15_anchor(tmp_path, policy)


def test_p29_7_m15_helper_reads_only_selected_wired_via_entry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "wired_via:\n"
        "  other_guard: >-\n"
        "    scripts/flight/close_pipeline.py:99\n"
        "  check_producer_registry: >-\n"
        "    scripts/flight/close_pipeline.py:12\n",
        encoding="utf-8",
    )
    close_pipeline = tmp_path / "scripts" / "flight" / "close_pipeline.py"
    close_pipeline.parent.mkdir(parents=True)
    close_pipeline.write_text(f"prefix\n{_M15_ANCHOR}\n", encoding="utf-8")
    _check_m15_anchor(tmp_path, policy)
    output = capsys.readouterr().out
    assert "declarada en linea 12" in output
    assert "declarada en linea 99" not in output


def test_p29_9_run_guard_propagates_registry_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warning = "cita desactualizada de registro"
    monkeypatch.setattr(cpr, "load_registry", lambda _path: {"productores": []})
    monkeypatch.setattr(
        cpr,
        "resolve_registry_citations",
        lambda _registry, _motor_root: ([], [warning]),
    )
    monkeypatch.setattr(cpr, "_resolve_base", lambda *_args: "base")
    monkeypatch.setattr(cpr, "_new_script_paths", lambda *_args: [])
    monkeypatch.setattr(cpr, "detect_live_database_copies", lambda _paths: [])
    monkeypatch.setattr(cpr, "detect_new_producers", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cpr, "_inventory_findings", lambda *_args: [])
    monkeypatch.setattr(
        cpr.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=101 * 1024**3),
    )

    verdict, rc, blocking, warnings = cpr.run_guard(tmp_path, tmp_path, "p29-9")

    assert verdict == "GREEN"
    assert rc == 0
    assert blocking == []
    assert warnings == [warning]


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


def test_h6_test_is_immune_to_uncommitted_foreign_changes(tmp_path: Path) -> None:
    """H6 (CO-256): un fichero ajeno sin commit en el working tree no debe tenirlo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    _commit(repo, "base")
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (repo / "allowed.txt").write_text("flt\n", encoding="utf-8")
    subprocess.run(["git", "add", "allowed.txt"], cwd=repo, check=True)
    _commit(repo, "flt change")
    # Cambio ajeno SIN commit en el working tree (lo que tineria el viejo test).
    (repo / "foreign.txt").write_text("ajeno sin commit\n", encoding="utf-8")
    diff_result = subprocess.run(
        ["git", "diff", "--name-only", base_sha, "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    changed = set(diff_result.stdout.splitlines())
    assert changed == {"allowed.txt"}


def test_m17_tr269_real_close_pipeline_run_aggregates_fail(tmp_path: Path) -> None:
    """H1 (CO-256): un productor YA commiteado y NO empujado hace FAIL via close_pipeline real."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    project = tmp_path / "project"
    project.mkdir()
    motor = tmp_path / "motor"
    shutil.copytree(ROOT / "scripts", motor / "scripts")
    shutil.copytree(ROOT / ".agent" / "config", motor / ".agent" / "config")
    shutil.copytree(ROOT / ".agent" / "rules", motor / ".agent" / "rules")
    for name in (
        "check_retro_p13.py",
        "check_pipeline_residues.py",
        "check_presuite.py",
    ):
        path = motor / "scripts" / "flight" / name
        if name == "check_presuite.py":
            path.write_text(
                """from __future__ import annotations

import subprocess
import sys


def run_bounded(
    argv, *, cwd, timeout_s, encoding, errors, env=None
):
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        timeout=timeout_s,
        capture_output=True,
        encoding=encoding,
        errors=errors,
        check=False,
    )


def _ps0a_observation(*_args):
    return 0, "ok", 0.0


def _ps0b_role_gate(*_args):
    return 0, "ok"


if __name__ == "__main__":
    print("VERDICT: GREEN")
""",
                encoding="utf-8",
            )
        else:
            path.write_text("print('VERDICT: GREEN')\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=motor, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=motor, check=True)
    subprocess.run(["git", "add", "scripts", ".agent"], cwd=motor, check=True)
    _commit(motor, "base")
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=motor, check=True)
    # Productor nuevo, sin registro, YA COMMITEADO localmente pero NUNCA empujado
    # (H1: el corte debe seguir viendolo; antes, con base=HEAD, se volvia invisible).
    (motor / "scripts" / "new_writer.py").write_text(
        "Path('unowned.json').write_text('y')\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "scripts/new_writer.py"], cwd=motor, check=True)
    _commit(motor, "unpushed ticket")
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
    l1_output = state["phases"]["L1"].get("output", "")
    assert "scripts/new_writer.py" in l1_output


def test_h1_base_is_merge_base_not_head_no_state_is_no_verificable(
    tmp_path: Path,
) -> None:
    """H1 (CO-256): sin estado (sin remote_sha_by_repo), jamas caer a HEAD."""
    verdict, rc, _blocking, warnings = cpr.run_guard(tmp_path, ROOT, "no-such-pipeline")
    assert verdict == "NO_VERIFICABLE"
    assert rc == 2
    assert not warnings


def test_h4_absent_start_photo_is_explicit_warn(tmp_path: Path) -> None:
    registry = {"productores": []}
    findings = cpr._inventory_findings(tmp_path, tmp_path, "nope", registry)
    assert findings == ["foto de arranque ausente (crecimiento no medido)"]


def test_h4_snapshot_start_then_check_detects_unregistered_growth(
    tmp_path: Path,
) -> None:
    """H4 (CO-256): subcomando propio escribe la foto de arranque; L1 compara."""
    project = tmp_path / "project"
    project.mkdir()
    motor = tmp_path / "motor"
    (motor / "scripts" / "flight").mkdir(parents=True)
    (motor / ".agent" / "config").mkdir(parents=True)
    shutil.copy(REGISTRY, motor / ".agent" / "config" / "producer_registry.yaml")

    rc = cpr.main(
        [
            "snapshot-start",
            "--project-root",
            str(project),
            "--motor-root",
            str(motor),
            "--pipeline",
            "h4",
        ]
    )
    assert rc == 0
    photo_path = (
        project / ".agent" / "runtime" / "pipeline_close" / "h4" / cpr.START_PHOTO_NAME
    )
    assert photo_path.is_file()

    # Retry con el mismo pipeline debe fallar alto, no sobreescribir en silencio.
    repeat_rc = cpr.main(
        [
            "snapshot-start",
            "--project-root",
            str(project),
            "--motor-root",
            str(motor),
            "--pipeline",
            "h4",
        ]
    )
    assert repeat_rc == 1

    (project / "crecioabc.txt").write_text("x", encoding="utf-8")
    registry = cpr.load_registry(motor / ".agent" / "config" / "producer_registry.yaml")
    findings = cpr._inventory_findings(project, motor, "h4", registry)
    assert any("crecimiento sin productor" in item for item in findings)


def test_h4_cold_subprocess_from_foreign_cwd_without_pythonpath_resolves_import(
    tmp_path: Path,
) -> None:
    """H4 (CO-256): close_pipeline invoca este guard como script (sys.executable
    + ruta), con ``cwd=motor_root`` y SIN anadir nada a sys.path; el caso real
    que fallo fue invocarlo desde OTRO cwd y sin PYTHONPATH en el entorno
    ('No module named scripts', snapshot-start rc 1, L1 siempre "inventario
    no verificable"). Reproduce eso exacto: subprocess real, cwd ajeno, env
    sin PYTHONPATH."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    foreign_cwd = tmp_path / "foreign_cwd"
    foreign_cwd.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    script = ROOT / "scripts" / "flight" / "check_producer_registry.py"

    snapshot = subprocess.run(
        [
            sys.executable,
            str(script),
            "snapshot-start",
            "--project-root",
            str(project),
            "--motor-root",
            str(ROOT),
            "--pipeline",
            "cold-h4",
        ],
        cwd=foreign_cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert snapshot.returncode == 0, snapshot.stdout + snapshot.stderr
    assert "No module named" not in (snapshot.stdout + snapshot.stderr)

    state_dir = project / ".agent" / "runtime" / "pipeline_close" / "cold-h4"
    (state_dir).mkdir(parents=True, exist_ok=True)
    head = subprocess.run(
        ["git", "rev-parse", "origin/main"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (state_dir / "state.json").write_text(
        json.dumps({"remote_sha_by_repo": {"motor": head}}), encoding="utf-8"
    )
    check = subprocess.run(
        [
            sys.executable,
            str(script),
            "check",
            "--project-root",
            str(project),
            "--motor-root",
            str(ROOT),
            "--pipeline",
            "cold-h4",
        ],
        cwd=foreign_cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = check.stdout + check.stderr
    # La foto de arranque ya existe (la escribio el snapshot-start de arriba
    # en el mismo pipeline/project), asi que L1 hace la comparacion real en
    # vez de WARNear por ausencia; lo que prueba el import resuelto en frio
    # es que NO aparece "no verificable" ni "No module named".
    assert "inventario no verificable" not in output, output
    assert "No module named" not in output, output
    assert "VERDICT: GREEN" in output, output
