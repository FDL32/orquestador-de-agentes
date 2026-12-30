"""Direct contract tests for the suite acceptance registry producer."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import scripts.suite_acceptance_registry as sar
from scripts.flight import check_producer_registry as cpr


ROOT = Path(__file__).resolve().parents[2]


NODE = "tests/test_x.py::test_x"
XDIST = importlib.metadata.version("pytest-xdist")


def _hash(value: bytes) -> str:
    """Return a deterministic test fingerprint."""
    return hashlib.sha256(value).hexdigest()


def _measurement(
    sha: str,
    parallel: bool,
    *,
    finished: str = "2026-12-22T10:00:00+00:00",
    nodeids=None,
) -> dict:
    """Create one realistic runner measurement."""
    nodeids = nodeids or [NODE]
    value = {
        "tested_commit_sha": sha,
        "interpreter_kind": "venv-local",
        "status": "finished",
        "exit_code": 0,
        "passed": 1,
        "skipped": 0,
        "failed_count": None,
        "errors": None,
        "failed_test_ids": [],
        "error_test_ids": [],
        "nodeids": nodeids,
        "collection_hash": sar.runner.collection_hash(nodeids),
        "test_statuses": {item: "passed" for item in nodeids},
        "xdist": {
            "requested": parallel,
            "requested_value": str(sar.runner.PARALLEL_WORKERS) if parallel else None,
            "enabled": parallel,
            "workers": sar.runner.PARALLEL_WORKERS if parallel else None,
            "dist": "loadfile" if parallel else "serial",
        },
        "huellas": {
            "tests/conftest.py": _hash(b"c"),
            "pytest.ini": _hash(b"i"),
            "parallel_contract": _hash(b"r"),
            "pytest_version": importlib.metadata.version("pytest"),
            "pytest_xdist_version": XDIST,
            "python_version": ".".join(str(part) for part in sys.version_info[:3]),
        },
        "level": "all",
        "args_mode": "default_discovery",
        "stamp_scope": "revalidated_at_window_close",
        "stamp_tree_dirty": False,
        "finished_at": finished,
        "audit_window_invalidated": None,
        "audit_window_check_error": None,
        "duration_s": 1.0,
        "run_id": sha,
        "log": "trial",
    }
    if not parallel:
        value["xdist"]["fallback_reason"] = "not_requested"
    else:
        value["leaks"] = []
        value["sys_path_restored_total"] = 1
        value["workers_observed"] = {
            f"gw{number}": 1 for number in range(sar.runner.PARALLEL_WORKERS)
        }
        for key in (
            "level",
            "args_mode",
            "stamp_scope",
            "finished_at",
            "audit_window_invalidated",
            "audit_window_check_error",
        ):
            value.pop(key, None)
    return value


def _trial(sha="sha-1", *, parallel=False) -> dict:
    """Return a valid trial object."""
    return {
        "serie": _measurement(sha, False),
        "paralelo": _measurement(sha, parallel),
        "fugas": [],
    }


def _setup(tmp_path, monkeypatch, *, count=1):
    """Create a synthetic repository and runner artifact directory."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tests").mkdir()
    (repo / "scripts").mkdir()
    (repo / "tests" / "conftest.py").write_bytes(b"c")
    (repo / "pytest.ini").write_bytes(b"i")
    (repo / "pyproject.toml").write_text(
        f'[dependency-groups]\ndev = ["pytest-xdist=={XDIST}"]\n', encoding="utf-8"
    )
    monkeypatch.setattr(sar.runner, "PROJECT_ROOT", repo)
    monkeypatch.setattr(sar.runner, "_decisive_fingerprint", lambda _root: _hash(b"r"))
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    monkeypatch.delenv(sar.runner.SHARD_ACCEPTANCE_REGISTRY_ENV, raising=False)
    registry = tmp_path / "acceptance" / "registry.json"
    serial = tmp_path / "last-run.json"
    serial.write_text(json.dumps(_measurement("sha-1", False)), encoding="utf-8")
    rehearsal = tmp_path / "rehearsal"
    rehearsal.mkdir()
    (rehearsal / "measurement.json").write_text(
        json.dumps(_measurement("sha-1", True)), encoding="utf-8"
    )
    (rehearsal / "fugas.json").write_text("[]", encoding="utf-8")
    return registry, serial, rehearsal


def _run_guard(registry, ident, serial, rehearsal):
    """Invoke guardar through its public command entry point."""
    return sar.main(
        [
            "guardar",
            "--registro",
            str(registry),
            "--id",
            ident,
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
    )


def _codes(capsys):
    """Extract the stable reason codes printed by a command."""
    return {
        line[2:].split(": ", 1)[0]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("- ")
    }


def _snapshot(root):
    """Capture every file byte. Before: root exists. During: read recursively. After: path-to-bytes map."""
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_n01_guarda_solo_lo_que_se_lee(tmp_path, monkeypatch, capsys):
    """n-01: guardar writes only the accepted projection."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    serial_data = json.loads(serial.read_text())
    rehearsal_data = json.loads((rehearsal / "measurement.json").read_text())
    serial_data.pop("audit_window_check_error")
    serial_data.pop("errors")
    rehearsal_data.pop("errors")
    serial.write_text(json.dumps(serial_data), encoding="utf-8")
    (rehearsal / "measurement.json").write_text(
        json.dumps(rehearsal_data), encoding="utf-8"
    )
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-01 rc"
    data = json.loads(
        (registry.parent / "ensayos" / "e1.json").read_text(encoding="utf-8")
    )
    assert set(data) == {"serie", "paralelo", "fugas"}, "n-01 envelope"
    common = [
        "collection_hash",
        "error_test_ids",
        "errors",
        "exit_code",
        "failed_count",
        "failed_test_ids",
        "huellas",
        "interpreter_kind",
        "nodeids",
        "passed",
        "skipped",
        "status",
        "test_statuses",
        "tested_commit_sha",
        "xdist",
    ]
    serial_keys = [
        *common,
        *[
            "args_mode",
            "audit_window_check_error",
            "audit_window_invalidated",
            "finished_at",
            "level",
            "stamp_scope",
            "stamp_tree_dirty",
        ],
    ]
    parallel_keys = [
        *common,
        "leaks",
        "stamp_tree_dirty",
        "sys_path_restored_total",
        "workers_observed",
    ]
    assert set(data["serie"]) == set(serial_keys), "n-01 serie keys"
    assert set(data["paralelo"]) == set(parallel_keys), "n-01 paralelo keys"
    assert data["serie"]["audit_window_check_error"] is None, "n-01 absent optional"
    assert data["serie"]["errors"] is None, "n-01 absent error"
    assert data["paralelo"]["errors"] is None, "n-01 absent parallel error"
    assert data["serie"]["xdist"] == serial_data["xdist"], "n-01 serial xdist"
    assert data["paralelo"]["xdist"] == rehearsal_data["xdist"], "n-01 parallel xdist"
    assert data["serie"]["huellas"] == serial_data["huellas"], (
        "n-01 serial fingerprints"
    )
    assert data["paralelo"]["huellas"] == rehearsal_data["huellas"], (
        "n-01 parallel fingerprints"
    )


def test_n01_sha256_de_los_bytes_escritos(tmp_path, monkeypatch, capsys):
    """n-01: the stored digest covers canonical UTF-8 bytes."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    nodeids = ["tests/test_\u00e9.py::test_x"]
    serial.write_text(
        json.dumps(_measurement("sha-1", False, nodeids=nodeids), ensure_ascii=False),
        encoding="utf-8",
    )
    (rehearsal / "measurement.json").write_text(
        json.dumps(_measurement("sha-1", True, nodeids=nodeids), ensure_ascii=False),
        encoding="utf-8",
    )
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-01 rc hash"
    data = (registry.parent / "ensayos" / "e1.json").read_bytes()
    canonical = (
        json.dumps(
            json.loads(data),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    assert data == canonical, "n-01 canonical bytes"
    assert (
        registry.parent / "ensayos" / "e1.json.sha256"
    ).read_text().strip() == _hash(data), "n-01 disk hash"


@pytest.mark.parametrize(
    "kind",
    ["serie_ausente", "serie_rota", "serie_no_objeto", "medicion_rota", "fugas_rota"],
    ids=[
        "serie_ausente",
        "serie_rota",
        "serie_no_objeto",
        "medicion_rota",
        "fugas_rota",
    ],
)
def test_n01_entrada_ilegible(kind, tmp_path, monkeypatch, capsys):
    """n-01: unreadable input returns rc 2 without creating artifacts."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    if kind == "serie_ausente":
        serial.unlink()
    elif kind == "serie_rota":
        serial.write_text("{", encoding="utf-8")
    elif kind == "serie_no_objeto":
        serial.write_text("[]", encoding="utf-8")
    elif kind == "medicion_rota":
        (rehearsal / "measurement.json").write_text("{", encoding="utf-8")
    else:
        (rehearsal / "fugas.json").write_text("{", encoding="utf-8")
    before = _snapshot(tmp_path)
    assert _run_guard(registry, "e1", serial, rehearsal) == 2, "n-01 input rc"
    assert not (registry.parent / "ensayos").exists(), "n-01 no output"
    assert before == _snapshot(tmp_path), "n-01 unchanged"


def _negative_pair(case, tmp_path, monkeypatch, capsys, prefix="n-02"):  # noqa: C901
    """Apply one negative mutation and assert only its reason family."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    series = json.loads(serial.read_text())
    parallel = json.loads((rehearsal / "measurement.json").read_text())
    if case == "sha":
        parallel["tested_commit_sha"] = "other"
    elif case == "coleccion":
        parallel["collection_hash"] = "other"
    elif case == "interprete":
        parallel["interpreter_kind"] = "other"
    elif case == "trabajadores":
        # The trials saved before WOT-2026-069z had half the workers.
        parallel["xdist"].update(
            requested_value=str(sar.runner.PARALLEL_WORKERS // 2),
            workers=sar.runner.PARALLEL_WORKERS // 2,
        )
    elif case == "dos_en_serie":
        parallel["xdist"] = series["xdist"].copy()
    elif case == "dos_en_paralelo":
        series["xdist"] = parallel["xdist"].copy()
    elif case == "estado":
        parallel["test_statuses"][NODE] = "skipped"
    elif case.startswith("exit_"):
        if case == "exit_ausente":
            series.pop("exit_code")
            parallel.pop("exit_code")
        else:
            series["exit_code"] = parallel["exit_code"] = (
                False if case == "exit_false" else 1
            )
    elif case in {"failed_count_1", "errors_1"}:
        series[case[:-2]] = parallel[case[:-2]] = 1
    elif case == "failed_count_false":
        series["failed_count"] = parallel["failed_count"] = False
    elif case == "failed_ids":
        series["failed_test_ids"] = parallel["failed_test_ids"] = [NODE]
    elif case == "error_ids":
        series["error_test_ids"] = parallel["error_test_ids"] = [NODE]
    elif case in {"estado_failed", "estado_error"}:
        series["test_statuses"][NODE] = parallel["test_statuses"][NODE] = (
            "failed" if case == "estado_failed" else "error"
        )
    elif case == "estado_lista":
        series["test_statuses"][NODE] = parallel["test_statuses"][NODE] = []
    elif case == "status_aborted":
        series["status"] = parallel["status"] = "aborted"
    elif case == "estados_vacios":
        series["test_statuses"] = parallel["test_statuses"] = {}
    elif case == "estados_sin_cubrir":
        nodes = [NODE, "tests/test_y.py::test_y"]
        series["nodeids"] = parallel["nodeids"] = nodes
        series["collection_hash"] = parallel["collection_hash"] = (
            sar.runner.collection_hash(nodes)
        )
        series["test_statuses"] = parallel["test_statuses"] = {NODE: "passed"}
    elif case == "fichero_ausente":
        (rehearsal / "fugas.json").unlink()
    elif case == "fichero_no_lista":
        (rehearsal / "fugas.json").write_text("{}", encoding="utf-8")
    elif case == "fichero_con_entrada":
        (rehearsal / "fugas.json").write_text("[1]", encoding="utf-8")
    elif case.startswith("leaks_"):
        (rehearsal / "fugas.json").write_text("[]", encoding="utf-8")
        if case == "leaks_ausente":
            parallel.pop("leaks")
        else:
            parallel["leaks"] = [1] if case == "leaks_con_entrada" else {}
    elif case == "sys_path_ausente":
        parallel.pop("sys_path_restored_total")
    elif case == "sys_path_bool":
        parallel["sys_path_restored_total"] = True
    elif case == "arbol_sucio":
        parallel["stamp_tree_dirty"] = True
    elif case == "arbol_ilegible":
        parallel["stamp_tree_dirty"] = None
    elif case == "arbol_ausente":
        parallel.pop("stamp_tree_dirty")
    elif case == "procesos_ausentes":
        parallel.pop("workers_observed")
    elif case == "procesos_de_menos":
        parallel["workers_observed"].popitem()
    serial.write_text(json.dumps(series), encoding="utf-8")
    (rehearsal / "measurement.json").write_text(json.dumps(parallel), encoding="utf-8")
    if prefix == "n-02" and case in {"dos_en_serie", "dos_en_paralelo"}:
        assert sar.motivos_comparador(series, parallel), f"n-02 {case} declared regime"
    before = _snapshot(tmp_path)
    rc = _run_guard(registry, "e1", serial, rehearsal)
    codes = _codes(capsys)
    field = {
        "exit_1": "exit_code",
        "exit_ausente": "exit_code",
        "exit_false": "exit_code",
        "failed_count_1": "failed_count",
        "errors_1": "errors",
        "failed_count_false": "failed_count",
        "failed_ids": "failed_test_ids",
        "error_ids": "error_test_ids",
        "status_aborted": "status",
    }.get(case, case)
    expected = (
        {"comparador"}
        if prefix == "n-02"
        else (
            {"comparador", "serie.estados", "paralelo.estados"}
            if case == "estado_lista"
            else (
                {f"serie.{field}", f"paralelo.{field}"}
                if case
                not in {
                    "estado_failed",
                    "estado_error",
                    "estados_vacios",
                    "estados_sin_cubrir",
                }
                else (
                    {"serie.estados", "paralelo.estados"}
                    if case in {"estado_failed", "estado_error"}
                    else {"serie.test_statuses", "paralelo.test_statuses"}
                )
            )
        )
    )
    if prefix == "n-05":
        expected = (
            {"paralelo.sys_path_restored_total"}
            if case.startswith("sys_path")
            else {"paralelo.stamp_tree_dirty"}
            if case.startswith("arbol")
            else {"paralelo.workers_observed"}
            if case.startswith("procesos")
            else ({"fugas"} if case.startswith("fichero") else {"paralelo.leaks"})
        )
    assert rc == 1, f"{prefix} {case} rc"
    assert codes == expected, f"{prefix} {case} codes"
    assert not (registry.parent / "ensayos").exists(), f"{prefix} {case} unchanged"
    assert before == _snapshot(tmp_path), f"{prefix} {case} bytes"


@pytest.mark.parametrize(
    "case",
    [
        "sha",
        "coleccion",
        "interprete",
        "trabajadores",
        "estado",
        "dos_en_serie",
        "dos_en_paralelo",
    ],
    ids=[
        "sha",
        "coleccion",
        "interprete",
        "trabajadores",
        "estado",
        "dos_en_serie",
        "dos_en_paralelo",
    ],
)
def test_n02_rechaza_lo_que_no_es_igual(case, tmp_path, monkeypatch, capsys):
    """n-02: comparison mismatches are rejected before writing."""
    assert _negative_pair(case, tmp_path, monkeypatch, capsys, "n-02") is None, (
        f"n-02 {case} helper"
    )


@pytest.mark.parametrize("case", ["null", "cero"], ids=["null", "cero"])
def test_n03_conteos_verdes(case, tmp_path, monkeypatch, capsys):
    """n-03: null and zero green counts are both accepted."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    if case == "cero":
        for path in (serial, rehearsal / "measurement.json"):
            data = json.loads(path.read_text())
            data["failed_count"] = data["errors"] = 0
            path.write_text(json.dumps(data))
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, f"n-03 {case} rc"


@pytest.mark.parametrize(
    "case",
    [
        "exit_1",
        "exit_ausente",
        "exit_false",
        "estado_failed",
        "estado_error",
        "estado_lista",
        "failed_count_1",
        "errors_1",
        "failed_count_false",
        "failed_ids",
        "error_ids",
        "status_aborted",
        "estados_vacios",
        "estados_sin_cubrir",
    ],
    ids=[
        "exit_1",
        "exit_ausente",
        "exit_false",
        "estado_failed",
        "estado_error",
        "estado_lista",
        "failed_count_1",
        "errors_1",
        "failed_count_false",
        "failed_ids",
        "error_ids",
        "status_aborted",
        "estados_vacios",
        "estados_sin_cubrir",
    ],
)
def test_n03_dos_rojos_iguales(case, tmp_path, monkeypatch, capsys):
    """n-03: a red result is never a closing suite."""
    assert _negative_pair(case, tmp_path, monkeypatch, capsys, "n-03") is None, (
        f"n-03 {case} helper"
    )


@pytest.mark.parametrize(
    "case",
    [
        "level",
        "args_mode",
        "stamp_scope",
        "stamp_tree_dirty",
        "stamp_tree_dirty_ausente",
        "finished_at",
        "finished_at_sin_zona",
        "audit_window_invalidated",
        "audit_window_check_error",
    ],
    ids=[
        "level",
        "args_mode",
        "stamp_scope",
        "stamp_tree_dirty",
        "stamp_tree_dirty_ausente",
        "finished_at",
        "finished_at_sin_zona",
        "audit_window_invalidated",
        "audit_window_check_error",
    ],
)
def test_n04_sello_canonico(case, tmp_path, monkeypatch, capsys):
    """n-04: every canonical serial seal field is enforced."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    data = json.loads(serial.read_text())
    if case == "level":
        data["level"] = "unit"
    elif case == "args_mode":
        data["args_mode"] = "explicit"
    elif case == "stamp_scope":
        data["stamp_scope"] = "other"
    elif case.startswith("stamp_tree_dirty"):
        if case == "stamp_tree_dirty":
            data["stamp_tree_dirty"] = True
        else:
            data.pop("stamp_tree_dirty")
    elif case == "finished_at":
        data.pop("finished_at")
    elif case == "finished_at_sin_zona":
        data["finished_at"] = "2026-12-22T10:00:00"
    else:
        data[case] = "bad"
    serial.write_text(json.dumps(data))
    before = _snapshot(tmp_path)
    assert _run_guard(registry, "e1", serial, rehearsal) == 1, f"n-04 {case} rc"
    field = (
        "stamp_tree_dirty"
        if case.startswith("stamp_tree_dirty")
        else ("finished_at" if case.startswith("finished_at") else case)
    )
    assert _codes(capsys) == {f"serie.{field}"}, f"n-04 {case} codes"
    assert before == _snapshot(tmp_path), f"n-04 {case} unchanged"


@pytest.mark.parametrize(
    "case",
    [
        "fichero_ausente",
        "fichero_no_lista",
        "fichero_con_entrada",
        "leaks_ausente",
        "leaks_no_lista",
        "leaks_con_entrada",
        "sys_path_ausente",
        "sys_path_bool",
        "arbol_sucio",
        "arbol_ilegible",
        "arbol_ausente",
        "procesos_ausentes",
        "procesos_de_menos",
    ],
    ids=[
        "fichero_ausente",
        "fichero_no_lista",
        "fichero_con_entrada",
        "leaks_ausente",
        "leaks_no_lista",
        "leaks_con_entrada",
        "sys_path_ausente",
        "sys_path_bool",
        "arbol_sucio",
        "arbol_ilegible",
        "arbol_ausente",
        "procesos_ausentes",
        "procesos_de_menos",
    ],
)
def test_n05_fugas(case, tmp_path, monkeypatch, capsys):
    """n-05: leak reports and restoration state are mandatory."""
    assert _negative_pair(case, tmp_path, monkeypatch, capsys, "n-05") is None, (
        f"n-05 {case} helper"
    )


@pytest.mark.parametrize(
    "case",
    [
        "ausente-conftest",
        "ausente-contrato",
        "ausente-ini",
        "ausente-pytest",
        "ausente-python",
        "ausente-xdist",
        "null-conftest",
        "null-contrato",
        "null-ini",
        "null-pytest",
        "null-python",
        "null-xdist",
        "mal_formada-conftest",
        "mal_formada-contrato",
        "mal_formada-ini",
        "mal_formada-pytest",
        "mal_formada-python",
        "mal_formada-xdist",
        "distinta-conftest",
        "distinta-contrato",
        "distinta-ini",
        "distinta-pytest",
        "distinta-python",
        "distinta-xdist",
    ],
    ids=[
        "ausente-conftest",
        "ausente-contrato",
        "ausente-ini",
        "ausente-pytest",
        "ausente-python",
        "ausente-xdist",
        "null-conftest",
        "null-contrato",
        "null-ini",
        "null-pytest",
        "null-python",
        "null-xdist",
        "mal_formada-conftest",
        "mal_formada-contrato",
        "mal_formada-ini",
        "mal_formada-pytest",
        "mal_formada-python",
        "mal_formada-xdist",
        "distinta-conftest",
        "distinta-contrato",
        "distinta-ini",
        "distinta-pytest",
        "distinta-python",
        "distinta-xdist",
    ],
)
def test_n06_huellas(case, tmp_path, monkeypatch, capsys):
    """n-06: every trial fingerprint is present and equal."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    form, key = case.split("-")
    data = json.loads(serial.read_text())
    parallel = json.loads((rehearsal / "measurement.json").read_text())
    name = {
        "conftest": "tests/conftest.py",
        "contrato": "parallel_contract",
        "ini": "pytest.ini",
        "pytest": "pytest_version",
        "python": "python_version",
        "xdist": "pytest_xdist_version",
    }[key]
    if form == "ausente":
        data["huellas"].pop(name)
        parallel["huellas"].pop(name)
    elif form == "null":
        data["huellas"][name] = parallel["huellas"][name] = None
    elif form == "mal_formada":
        data["huellas"][name] = parallel["huellas"][name] = "bad"
    else:
        parallel["huellas"][name] = (
            "9.9.9" if name.endswith("_version") else _hash(b"other")
        )
    serial.write_text(json.dumps(data))
    (rehearsal / "measurement.json").write_text(json.dumps(parallel))
    before = _snapshot(tmp_path)
    assert _run_guard(registry, "e1", serial, rehearsal) == 1, f"n-06 {case} rc"
    form, key = case.split("-")
    name = {
        "conftest": "tests/conftest.py",
        "contrato": "parallel_contract",
        "ini": "pytest.ini",
        "pytest": "pytest_version",
        "python": "python_version",
        "xdist": "pytest_xdist_version",
    }[key]
    expected = (
        {f"huellas.{name}"}
        if form == "distinta"
        else {f"serie.huellas.{name}", f"paralelo.huellas.{name}"}
    )
    assert _codes(capsys) == expected, f"n-06 {case} codes"
    assert before == _snapshot(tmp_path), f"n-06 {case} unchanged"


def _save_three(tmp_path, monkeypatch):
    """Save three valid trials and return their registry and identifiers."""
    registry, _serial, _rehearsal = _setup(tmp_path, monkeypatch)
    registry.parent.mkdir(exist_ok=True)
    for n in range(1, 4):
        stamps = {
            1: "2026-12-21T10:00:00+00:00",
            2: "2026-12-23T00:00:00+02:00",
            3: "2026-12-22T21:00:00+00:00",
        }
        stamp = stamps[n]
        s = tmp_path / f"s{n}.json"
        r = tmp_path / f"r{n}"
        r.mkdir()
        s.write_text(json.dumps(_measurement(f"sha-{n}", False, finished=stamp)))
        (r / "measurement.json").write_text(
            json.dumps(_measurement(f"sha-{n}", True, finished=stamp))
        )
        (r / "fugas.json").write_text("[]")
        assert _run_guard(registry, f"e{n}", s, r) == 0, f"n-07 save {n}"
    ids = ["e1", "e2", "e3"]
    return registry, ids


def _emit_three(registry, ids):
    """Emit three saved trials. Before: files exist. During: call public emit. After: registry exists."""
    id_args = [item for ident in ids for item in ("--id", ident)]
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                *id_args,
            ]
        )
        == 0
    ), "n-07 prior registry"


def test_n07_emite_y_lo_acepta_el_cargador(tmp_path, monkeypatch, capsys):
    """n-07: three valid trials produce a loader-accepted registry."""
    registry, ids = _save_three(tmp_path, monkeypatch)
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                *sum((["--id", i] for i in ids), []),  # noqa: RUF017
            ]
        )
        == 0
    ), "n-07 emit rc"
    assert sar.cargar(registry) == "ok", "n-07 loader"
    loaded, reason, _ = sar.runner._load_shard_acceptance_registry(registry)
    assert reason == "ok", "n-07 loader reason"
    assert loaded.mode == "loadfile", "n-07 loader mode"
    assert loaded.processes == sar.runner.PARALLEL_WORKERS, "n-07 loader processes"
    assert loaded.parallel_files == ("tests",), "n-07 loader files"
    output = json.loads(registry.read_text())
    assert output["parallel_lane"] == ["tests"], "n-07 lane"
    assert set(output["huellas"]) == {
        "tests/conftest.py",
        "pytest.ini",
        "parallel_contract",
        "pytest_version",
        "pytest_xdist_version",
        "python_version",
        "lista_serie",
    }, "n-07 fingerprints"
    assert [item["id"] for item in output["ensayos"]] == ids, "n-07 trial ids"
    assert set(path.name for path in registry.parent.iterdir()) == {
        "registry.json",
        "ensayos",
    }, "n-07 files"


def test_n07_medido_en_la_serie_mas_reciente(tmp_path, monkeypatch, capsys):
    """n-07: measured-at follows the newest zoned serial timestamp."""
    registry, ids = _save_three(tmp_path, monkeypatch)
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                *sum((["--id", i] for i in ids), []),  # noqa: RUF017
            ]
        )
        == 0
    ), "n-07 measured rc"
    assert json.loads(registry.read_text())["medido_en"]["sha"] == "sha-2", (
        "n-07 measured sha"
    )
    assert (
        json.loads(registry.read_text())["medido_en"]["fecha"]
        == "2026-12-23T00:00:00+02:00"
    ), "n-07 measured date"


@pytest.mark.parametrize(
    "case",
    ["dos_sha", "dos_ids", "id_repetido", "fichero_cambiado", "otras_huellas"],
    ids=["dos_sha", "dos_ids", "id_repetido", "fichero_cambiado", "otras_huellas"],
)
def test_n07_rechaza(case, tmp_path, monkeypatch, capsys):
    """n-07: emission rejects duplicate identities or changed provenance."""
    registry, ids = _save_three(tmp_path, monkeypatch)
    _emit_three(registry, ids)
    before = registry.read_bytes() if registry.exists() else b""
    registry.write_bytes(before + b"\n")
    before = registry.read_bytes()
    if case in {"dos_sha", "otras_huellas"}:
        path = registry.parent / "ensayos" / "e2.json"
        data = json.loads(path.read_text())
        if case == "dos_sha":
            data["serie"]["tested_commit_sha"] = data["paralelo"][
                "tested_commit_sha"
            ] = "sha-1"
        else:
            data["serie"]["huellas"]["tests/conftest.py"] = data["paralelo"]["huellas"][
                "tests/conftest.py"
            ] = _hash(b"other")
        raw = json.dumps(data).encode()
        path.write_bytes(raw)
        path.with_name(path.name + ".sha256").write_text(_hash(raw))
    elif case == "fichero_cambiado":
        (tmp_path / "repo" / "tests" / "conftest.py").write_bytes(b"changed")
    tree_before = _snapshot(tmp_path)
    chosen = (
        ids
        if case not in {"dos_ids", "id_repetido"}
        else (["e1", "e2"] if case == "dos_ids" else ["e1", "e1", "e2"])
    )
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                *sum((["--id", i] for i in chosen), []),  # noqa: RUF017
            ]
        )
        == 1
    ), f"n-07 {case} rc"
    codes = _codes(capsys)
    expected = (
        {"garantia.parallel_pass_repeated"}
        if case == "dos_sha"
        else (
            {"ids"}
            if case in {"dos_ids", "id_repetido"}
            else (
                {"huellas_entre_ensayos"} if case == "otras_huellas" else {"cargador"}
            )
        )
    )
    assert codes == expected, f"n-07 {case} codes"
    assert (registry.read_bytes() if registry.exists() else b"") == before, (
        f"n-07 {case} prior"
    )
    assert _snapshot(tmp_path) == tree_before, f"n-07 {case} no debris"


def test_n07_el_motivo_del_cargador_se_ve(tmp_path, monkeypatch, capsys):
    """n-07: the real loader reason is visible to the caller."""
    registry, _ids = _save_three(tmp_path, monkeypatch)
    (tmp_path / "repo" / "tests" / "conftest.py").write_bytes(b"changed")
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                "--id",
                "e1",
                "--id",
                "e2",
                "--id",
                "e3",
            ]
        )
        == 1
    ), "n-07 loader rc"
    output = capsys.readouterr().out
    assert "cargador: invalido (huella divergente: tests/conftest.py)" in output, (
        "n-07 loader reason"
    )


def test_n07_reemplazo_fallido_deja_el_anterior(tmp_path, monkeypatch, capsys):
    """n-07: a failed replacement preserves the previous registry."""
    registry, ids = _save_three(tmp_path, monkeypatch)
    _emit_three(registry, ids)
    before = registry.read_bytes() if registry.exists() else b""
    registry.write_bytes(before + b"\n")
    before = registry.read_bytes()
    tree_before = _snapshot(tmp_path)
    monkeypatch.setattr(
        sar.os, "replace", lambda *_: (_ for _ in ()).throw(PermissionError("no"))
    )
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                *sum((["--id", ident] for ident in ids), []),  # noqa: RUF017
            ]
        )
        == 1
    ), "n-07 replacement rc"
    assert _codes(capsys) == {"escritura"}, "n-07 replacement code"
    assert registry.exists() and registry.read_bytes() == before, (
        "n-07 replacement prior"
    )
    assert _snapshot(tmp_path) == tree_before, "n-07 replacement no debris"


def test_n08_garantias_cumplidas(tmp_path, monkeypatch, capsys):
    """n-08: all guarantees pass for three independent trials."""
    ensayos = [_trial(f"sha-{n}", parallel=True) for n in range(1, 4)]
    for n, ensayo in enumerate(ensayos, 1):
        ensayo["paralelo"]["sys_path_restored_total"] = n
    ids = ["e1", "e2", "e3"]
    result = sar.evaluar_garantias(ids, ensayos)
    assert all(x["passed"] is True for x in result.values()), "n-08 all guarantees"
    assert result["parallel_pass_repeated"]["runs"] == 2, "n-08 runs"
    assert result["parallel_pass_repeated"].get("ensayos") == ids, "n-08 ids"
    assert result["parallel_pass_repeated"].get("nota"), "n-08 note"
    assert result["worker_state_leak_detector"].get("sys_path_restored_total") == {
        "e1": 1,
        "e2": 2,
        "e3": 3,
    }, "n-08 restoration totals"


@pytest.mark.parametrize(
    "case",
    [
        "paralelo_rojo",
        "paralelo_sin_exit_code",
        "paralelo_dos_trabajadores",
        "dos_sha_iguales",
        "serie_roja",
        "serie_sin_level",
        "serie_en_paralelo",
        "coleccion_distinta",
        "coleccion_ausente",
        "nodeids_ausentes",
        "nodeids_distintos",
        "nodeids_null",
        "nodeids_no_hashables",
        "estados_distintos",
        "estados_ausentes",
        "estados_lista",
        "lados_de_otro_tipo",
        "fugas_con_entrada",
        "fugas_ausente",
        "leaks_con_entrada",
        "leaks_ausente",
        "sys_path_ausente",
        "ensayo_vacio",
        "dos_ensayos",
    ],
    ids=[
        "paralelo_rojo",
        "paralelo_sin_exit_code",
        "paralelo_dos_trabajadores",
        "dos_sha_iguales",
        "serie_roja",
        "serie_sin_level",
        "serie_en_paralelo",
        "coleccion_distinta",
        "coleccion_ausente",
        "nodeids_ausentes",
        "nodeids_distintos",
        "nodeids_null",
        "nodeids_no_hashables",
        "estados_distintos",
        "estados_ausentes",
        "estados_lista",
        "lados_de_otro_tipo",
        "fugas_con_entrada",
        "fugas_ausente",
        "leaks_con_entrada",
        "leaks_ausente",
        "sys_path_ausente",
        "ensayo_vacio",
        "dos_ensayos",
    ],
)
def test_n08_condicion_incumplida(case, tmp_path, monkeypatch, capsys):  # noqa: C901
    """n-08: each broken condition makes its owning guarantee false."""
    ensayos = [_trial(f"sha-{n}", parallel=True) for n in range(1, 4)]
    second = ensayos[1]
    if case == "ensayo_vacio":
        ensayos[1] = {}
    elif case == "dos_ensayos":
        ensayos = ensayos[:2]
    elif case == "paralelo_rojo":
        second["paralelo"]["status"] = "aborted"
    elif case == "paralelo_sin_exit_code":
        second["paralelo"].pop("exit_code")
    elif case == "paralelo_dos_trabajadores":
        second["paralelo"]["xdist"]["workers"] = sar.runner.PARALLEL_WORKERS // 2
    elif case == "dos_sha_iguales":
        second["paralelo"]["tested_commit_sha"] = "sha-1"
    elif case == "serie_roja":
        second["serie"]["status"] = "aborted"
    elif case == "serie_sin_level":
        second["serie"].pop("level")
    elif case == "serie_en_paralelo":
        second["serie"]["xdist"] = second["paralelo"]["xdist"].copy()
    elif case == "coleccion_distinta":
        second["paralelo"]["collection_hash"] = "other"
    elif case == "coleccion_ausente":
        for value in (second["serie"], second["paralelo"]):
            value.pop("collection_hash")
    elif case == "nodeids_ausentes":
        for value in (second["serie"], second["paralelo"]):
            value.pop("nodeids")
    elif case == "nodeids_distintos":
        nodes = [NODE, "tests/test_y.py::test_y"]
        second["serie"] = _measurement("sha-2", False, nodeids=nodes)
        second["paralelo"] = _measurement("sha-2", True, nodeids=[NODE])
        second["paralelo"]["test_statuses"][nodes[1]] = "passed"
    elif case == "nodeids_null":
        second["serie"]["nodeids"] = second["paralelo"]["nodeids"] = None
    elif case == "nodeids_no_hashables":
        second["serie"]["nodeids"] = second["paralelo"]["nodeids"] = [["a"]]
    elif case == "estados_distintos":
        second["paralelo"]["test_statuses"][NODE] = "skipped"
    elif case == "estados_ausentes":
        for value in (second["serie"], second["paralelo"]):
            value.pop("test_statuses")
    elif case in {"fugas_con_entrada", "fugas_ausente"}:
        second["fugas"] = [1] if case.endswith("entrada") else None
    elif case in {"leaks_con_entrada", "leaks_ausente"}:
        second["paralelo"]["leaks"] = [1] if case.endswith("entrada") else None
    elif case == "sys_path_ausente":
        second["paralelo"].pop("sys_path_restored_total")
    elif case == "estados_lista":
        second["serie"]["test_statuses"] = second["paralelo"]["test_statuses"] = []
    elif case == "lados_de_otro_tipo":
        ensayos[1] = {"serie": [], "paralelo": "x", "fugas": []}
    expected = {
        "paralelo_rojo": "parallel_pass_repeated",
        "paralelo_sin_exit_code": "parallel_pass_repeated",
        "paralelo_dos_trabajadores": "parallel_pass_repeated",
        "dos_sha_iguales": "parallel_pass_repeated",
        "serie_roja": "serial_closing_suite",
        "serie_sin_level": "serial_closing_suite",
        "serie_en_paralelo": "serial_closing_suite",
        "coleccion_distinta": "collection_hash_matches_serial",
        "coleccion_ausente": "collection_hash_matches_serial",
        "nodeids_ausentes": "parallel_pass_repeated serial_closing_suite collection_hash_matches_serial per_test_comparison",
        "nodeids_distintos": "parallel_pass_repeated collection_hash_matches_serial per_test_comparison",
        "nodeids_null": "parallel_pass_repeated serial_closing_suite collection_hash_matches_serial per_test_comparison",
        "nodeids_no_hashables": "parallel_pass_repeated serial_closing_suite collection_hash_matches_serial per_test_comparison",
        "estados_distintos": "per_test_comparison",
        "estados_ausentes": "parallel_pass_repeated serial_closing_suite per_test_comparison",
        "estados_lista": "parallel_pass_repeated serial_closing_suite per_test_comparison",
        "lados_de_otro_tipo": "parallel_pass_repeated serial_closing_suite collection_hash_matches_serial per_test_comparison worker_state_leak_detector worker_session_tmp_isolation",
        "fugas_con_entrada": "worker_state_leak_detector worker_session_tmp_isolation",
        "fugas_ausente": "worker_state_leak_detector worker_session_tmp_isolation",
        "leaks_con_entrada": "worker_state_leak_detector worker_session_tmp_isolation",
        "leaks_ausente": "worker_state_leak_detector worker_session_tmp_isolation",
        "sys_path_ausente": "worker_state_leak_detector",
        "ensayo_vacio": "parallel_pass_repeated serial_closing_suite collection_hash_matches_serial per_test_comparison worker_state_leak_detector worker_session_tmp_isolation",
        "dos_ensayos": "parallel_pass_repeated serial_closing_suite collection_hash_matches_serial per_test_comparison worker_state_leak_detector worker_session_tmp_isolation",
    }[case].split()
    result = sar.evaluar_garantias(["e1", "e2", "e3"], ensayos)
    assert {
        name for name, value in result.items() if value["passed"] is not True
    } == set(expected), f"n-08 {case} false"


@pytest.mark.parametrize(
    "case",
    [
        "parallel_pass_repeated",
        "serial_closing_suite",
        "collection_hash_matches_serial",
        "per_test_comparison",
        "worker_state_leak_detector",
        "worker_session_tmp_isolation",
    ],
    ids=[
        "parallel_pass_repeated",
        "serial_closing_suite",
        "collection_hash_matches_serial",
        "per_test_comparison",
        "worker_state_leak_detector",
        "worker_session_tmp_isolation",
    ],
)
def test_n08_emitir_rechaza_la_no_cumplida(case, tmp_path, monkeypatch, capsys):
    """n-08: emission reports a failed guarantee."""
    registry, _ids = _save_three(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    original = sar.evaluar_garantias
    monkeypatch.setattr(
        sar,
        "evaluar_garantias",
        lambda ids, values: {**original(ids, values), case: {"passed": False}},
    )
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                "--id",
                "e1",
                "--id",
                "e2",
                "--id",
                "e3",
            ]
        )
        == 1
    ), f"n-08 {case} rc"
    codes = _codes(capsys)
    assert codes == {f"garantia.{case}"}, f"n-08 {case} code"
    assert before == _snapshot(tmp_path), f"n-08 {case} unchanged"


@pytest.mark.parametrize(
    "case",
    ["campo", "sin_sha256", "rehecho_en_rojo"],
    ids=["campo", "sin_sha256", "rehecho_en_rojo"],
)
def test_n09_ensayo_alterado(case, tmp_path, monkeypatch, capsys):
    """n-09: saved trial bytes and validation are checked at emission."""
    registry, _ids = _save_three(tmp_path, monkeypatch)
    before = registry.read_bytes() if registry.exists() else b""
    path = registry.parent / "ensayos" / "e1.json"
    data = json.loads(path.read_text())
    if case == "campo":
        data["paralelo"]["sys_path_restored_total"] = 2
        path.write_text(json.dumps(data))
    elif case == "sin_sha256":
        path.with_name(path.name + ".sha256").unlink()
    else:
        data["serie"]["exit_code"] = data["paralelo"]["exit_code"] = 1
        path.write_text(json.dumps(data))
        path.with_name(path.name + ".sha256").write_text(_hash(path.read_bytes()))
    tree_before = _snapshot(tmp_path)
    assert (
        sar.main(
            [
                "emitir",
                "--registro",
                str(registry),
                "--id",
                "e1",
                "--id",
                "e2",
                "--id",
                "e3",
            ]
        )
        == 1
    ), f"n-09 {case} rc"
    codes = _codes(capsys)
    expected = (
        {"sha256.e1"}
        if case in {"campo", "sin_sha256"}
        else {"ensayo.e1.serie.exit_code", "ensayo.e1.paralelo.exit_code"}
    )
    assert codes == expected, f"n-09 {case} codes"
    assert (registry.read_bytes() if registry.exists() else b"") == before, (
        f"n-09 {case} prior"
    )
    assert _snapshot(tmp_path) == tree_before, f"n-09 {case} no debris"


@pytest.mark.parametrize(
    "case",
    ["registro", "env", "las_dos", "relativa"],
    ids=["registro", "env", "las_dos", "relativa"],
)
def test_n10_ruta_explicita(case, tmp_path, monkeypatch, capsys):
    """n-10: explicit registry selection wins over the environment."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    env = tmp_path / "env.json"
    if case == "registro":
        monkeypatch.delenv(sar.runner.SHARD_ACCEPTANCE_REGISTRY_ENV, raising=False)
        args = [
            "guardar",
            "--registro",
            str(registry),
            "--id",
            "e1",
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
        target = registry
    elif case == "env":
        monkeypatch.setenv(sar.runner.SHARD_ACCEPTANCE_REGISTRY_ENV, str(env))
        args = [
            "guardar",
            "--id",
            "e1",
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
        target = env
    elif case == "las_dos":
        monkeypatch.setenv(sar.runner.SHARD_ACCEPTANCE_REGISTRY_ENV, str(env))
        args = [
            "guardar",
            "--registro",
            str(registry),
            "--id",
            "e1",
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
        target = registry
    else:
        monkeypatch.delenv(sar.runner.SHARD_ACCEPTANCE_REGISTRY_ENV, raising=False)
        monkeypatch.chdir(tmp_path)
        args = [
            "guardar",
            "--registro",
            "relative/registry.json",
            "--id",
            "e1",
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
        target = tmp_path / "relative" / "registry.json"
    assert sar.main(args) == 0, f"n-10 {case} rc"
    assert (target.parent / "ensayos" / "e1.json").exists(), f"n-10 {case} target"
    created = {path for path in _snapshot(tmp_path) if path not in before}
    expected = {
        (target.parent / "ensayos" / name).relative_to(tmp_path)
        for name in ("e1.json", "e1.json.sha256")
    }
    assert created == expected, f"n-10 {case} only target"
    if case == "las_dos":
        assert not (env.parent / "ensayos").exists(), "n-10 las_dos only explicit"


@pytest.mark.parametrize(
    "case", ["guardar", "emitir", "vacia"], ids=["guardar", "emitir", "vacia"]
)
def test_n10_sin_ruta(case, tmp_path, monkeypatch, capsys):
    """n-10: no implicit default registry is used."""
    monkeypatch.delenv(sar.runner.SHARD_ACCEPTANCE_REGISTRY_ENV, raising=False)
    _registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    assert sar.ruta_registro(None) is None, f"n-10 {case} no default"
    args = (
        [
            "guardar",
            "--id",
            "e1",
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
        if case == "guardar"
        else ["emitir", "--id", "e1"]
    )
    if case == "vacia":
        args = [
            "guardar",
            "--registro",
            "",
            "--id",
            "e1",
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
    assert sar.main(args) == 2, f"n-10 {case} rc"
    assert before == _snapshot(tmp_path), f"n-10 {case} unchanged"


def test_n11_repetir_no_cambia_nada(tmp_path, monkeypatch, capsys):
    """n-11: repeating the same save is idempotent."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-11 first"
    before = _snapshot(tmp_path)
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-11 second"
    assert _snapshot(tmp_path) == before, "n-11 bytes"


def test_n11_completa_el_sha256(tmp_path, monkeypatch, capsys):
    """n-11: an absent digest is completed without changing trial bytes."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-11 save"
    before = _snapshot(tmp_path)
    p = registry.parent / "ensayos" / "e1.json.sha256"
    p.unlink()
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-11 complete"
    assert p.exists(), "n-11 digest"
    assert (registry.parent / "ensayos" / "e1.json").read_bytes() == before[
        Path("acceptance/ensayos/e1.json")
    ], "n-11 trial bytes"
    assert p.read_text().strip() == _hash(
        (registry.parent / "ensayos" / "e1.json").read_bytes()
    ), "n-11 completed digest"


@pytest.mark.parametrize(
    "case",
    ["punto_punto", "barra", "contrabarra", "unidad", "vacio", "al_emitir", "sin_id"],
    ids=[
        "punto_punto",
        "barra",
        "contrabarra",
        "unidad",
        "vacio",
        "al_emitir",
        "sin_id",
    ],
)
def test_n11_id_invalido(case, tmp_path, monkeypatch, capsys):
    """n-11: path-like identifiers are rejected before I/O."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    ident = {
        "punto_punto": "../x",
        "barra": "a/b",
        "contrabarra": "a\\b",
        "unidad": "C:x",
        "vacio": "",
        "al_emitir": "../x",
    }.get(case, "")
    args = (
        [
            "guardar",
            "--registro",
            str(registry),
            "--serie",
            str(serial),
            "--ensayo",
            str(rehearsal),
        ]
        if case == "sin_id"
        else (
            [
                "emitir",
                "--registro",
                str(registry),
                "--id",
                ident,
                "--id",
                "b",
                "--id",
                "c",
            ]
            if case == "al_emitir"
            else [
                "guardar",
                "--registro",
                str(registry),
                "--id",
                ident,
                "--serie",
                str(serial),
                "--ensayo",
                str(rehearsal),
            ]
        )
    )
    assert sar.main(args) == 2, f"n-11 {case} rc"
    assert before == _snapshot(tmp_path), f"n-11 {case} unchanged"


def test_n11_mismo_id_otro_contenido(tmp_path, monkeypatch, capsys):
    """n-11: a different payload cannot reuse an identifier."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-11 save"
    data = json.loads(serial.read_text())
    parallel = json.loads((rehearsal / "measurement.json").read_text())
    data["huellas"]["tests/conftest.py"] = parallel["huellas"]["tests/conftest.py"] = (
        _hash(b"other")
    )
    serial.write_text(json.dumps(data))
    (rehearsal / "measurement.json").write_text(json.dumps(parallel))
    before = _snapshot(tmp_path)
    assert _run_guard(registry, "e1", serial, rehearsal) == 1, "n-11 occupied"
    after = _snapshot(tmp_path)
    assert _codes(capsys) == {"id_ocupado"}, "n-11 occupied code"
    assert after == before, "n-11 occupied unchanged"


def test_n11_sha256_ajeno(tmp_path, monkeypatch, capsys):
    """n-11: an unrelated stored digest is rejected."""
    registry, serial, rehearsal = _setup(tmp_path, monkeypatch)
    assert _run_guard(registry, "e1", serial, rehearsal) == 0, "n-11 save"
    (registry.parent / "ensayos" / "e1.json.sha256").write_text("0" * 64)
    before = _snapshot(tmp_path)
    assert _run_guard(registry, "e1", serial, rehearsal) == 1, "n-11 digest"
    after = _snapshot(tmp_path)
    assert _codes(capsys) == {"sha256.e1"}, "n-11 digest code"
    assert after == before, "n-11 digest unchanged"


def test_n12_registrado_con_cita_unica(tmp_path, monkeypatch, capsys):
    """n-12: the producer registry entry is present."""
    registry_path = ROOT / ".agent" / "config" / "producer_registry.yaml"
    registry = cpr.load_registry(registry_path)
    entries = [
        entry
        for entry in registry["productores"]
        if "suite_acceptance_registry.py" in entry.get("dueno", "")
    ]
    assert len(entries) == 1, "n-12 one producer entry"
    selected = {"productores": entries}
    assert cpr.validate_registry(selected) == [], "n-12 registry schema"
    blocking, warnings = cpr.resolve_registry_citations(selected, ROOT)
    assert blocking == [], "n-12 citation blocking"
    assert warnings == [], "n-12 citation warnings"


def test_n12_sin_productor_nuevo(tmp_path, monkeypatch, capsys):
    """n-12: the producer is not an unregistered new producer."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "base",
            "-q",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "scripts" / "suite_acceptance_registry.py").write_bytes(
        (ROOT / "scripts" / "suite_acceptance_registry.py").read_bytes()
    )
    real = cpr.load_registry(ROOT / ".agent" / "config" / "producer_registry.yaml")
    assert cpr.detect_new_producers(repo, "HEAD", real) == [], (
        "n-12 registered producer"
    )
    assert cpr.detect_new_producers(repo, "HEAD", {"productores": []}), (
        "n-12 missing producer"
    )


def test_n12_help_desde_otra_carpeta(tmp_path, monkeypatch, capsys):
    """n-12: help works from a foreign cwd."""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str((ROOT / "scripts" / "suite_acceptance_registry.py").resolve()),
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "n-12 help rc"


def test_n12_importacion_en_frio(tmp_path, monkeypatch, capsys):
    """n-12: the new script imports through its cold path."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "check_cold_script_imports.py"),
            "--staged",
            str(ROOT / "scripts" / "suite_acceptance_registry.py"),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, "n-12 import rc"
    assert "hallazgos=0" in result.stdout, "n-12 import findings"
    help_result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "suite_acceptance_registry.py"),
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
    )
    assert help_result.returncode == 0, "n-12 cold help"
