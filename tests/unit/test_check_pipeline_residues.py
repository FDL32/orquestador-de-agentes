"""Focused tests for the read-only basic pipeline residue guard.

Before: synthetic roots model the closed basic census scope from WOT-2026-239g.
During: exercise the hashes, closed classification vocabulary, CLI contract,
wiring probe and real L2 dispatch path.
After: the guard is proven read-only and fail-closed without modifying any
production consumer or wiring policy.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from scripts.flight import check_pipeline_residues as guard, close_pipeline as cp


ROOT = Path(__file__).resolve().parents[2]


def _write_pipeline_state(
    project_root: Path, pipeline: str, created_at: datetime
) -> Path:
    """Before: a synthetic destination has a pipeline id and timestamp.
    During: write only the minimal durable state consumed by the guard.
    After: return the state path for subprocess and window tests.
    """

    path = (
        project_root / ".agent" / "runtime" / "pipeline_close" / pipeline / "state.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"created_at": created_at.isoformat()}), encoding="utf-8"
    )
    return path


def _candidate_tree(root: Path) -> list[guard.Candidate]:
    """Before: ``root`` is an empty synthetic photo directory.
    During: create one candidate for each approved basic root family.
    After: return the same paths used by the m-01 and m-02 tests.
    """

    co = root / "Temp" / "co190"
    worktree_a = root / "worktrees" / "triaje-tr101"
    worktree_b = root / "worktrees" / "triaje-tr102"
    sandbox_a = worktree_a / "tests" / "sandbox"
    sandbox_b = worktree_b / "tests" / "sandbox"
    delivery = root / "w" / "i754"
    for path in (co, worktree_a, worktree_b, sandbox_a, sandbox_b, delivery):
        path.mkdir(parents=True, exist_ok=True)
    (co / "co.py").write_text("co\n", encoding="utf-8")
    (worktree_a / "branch.txt").write_text("triaje-tr101\n", encoding="utf-8")
    (worktree_b / "branch.txt").write_text("triaje-tr102\n", encoding="utf-8")
    (sandbox_a / "evidence.md").write_text("a\n", encoding="utf-8")
    (sandbox_b / "evidence.md").write_text("b\n", encoding="utf-8")
    (delivery / "receipt.json").write_text("{}\n", encoding="utf-8")
    return [
        guard.Candidate(co, "co"),
        guard.Candidate(worktree_a, "worktree"),
        guard.Candidate(worktree_b, "worktree"),
        guard.Candidate(sandbox_a, "sandbox"),
        guard.Candidate(sandbox_b, "sandbox"),
        guard.Candidate(delivery, "delivery"),
    ]


def _run(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    """Before: ``args`` is a complete executable command.
    During: run it with captured text and no shell pipeline.
    After: return the producer's real completed-process result.
    """

    return subprocess.run(
        list(args), cwd=cwd, text=True, capture_output=True, check=False
    )


def _init_git_repository(path: Path) -> None:
    """Before: ``path`` is an empty directory used as a motor fixture.
    During: initialize a real Git repository without creating worktrees.
    After: Git discovery can distinguish an empty photo from an unavailable
    repository.
    """

    _run("git", "init", str(path)).check_returncode()


def test_m01_basic_photo_emits_list_and_hashes_and_mutation_fails(tmp_path: Path):
    """The synthetic six-root photo emits list and per-entry hashes."""

    report = guard.census(_candidate_tree(tmp_path), pipeline="vuelo-test")
    assert report["status"] == "LIMPIO"
    assert len(report["entries"]) == 6
    assert len(report["list_sha256"]) == 64
    assert all(len(entry["sha256"]) == 64 for entry in report["entries"])
    report["entries"][0]["path"] += "-mutated"
    assert (
        guard._sha256_bytes(guard._canonical(report["entries"]))
        != report["list_sha256"]
    )


def test_m02_census_is_read_only(tmp_path: Path):
    """A before/after filesystem snapshot is identical after census."""

    candidates = _candidate_tree(tmp_path)
    before = sorted(
        str(path.relative_to(tmp_path))
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    guard.census(candidates, pipeline="vuelo-test")
    after = sorted(
        str(path.relative_to(tmp_path))
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    assert after == before


def test_m03_unknown_residue_is_sucio_and_unclassified(tmp_path: Path):
    """An unrecognized selector remains without a class and makes SUCIO."""

    unknown = tmp_path / "unexpected-residue"
    unknown.mkdir()
    report = guard.census([guard.Candidate(unknown, "unknown")], pipeline="vuelo-test")
    assert report["status"] == "SUCIO"
    assert report["entries"][0]["class"] is None
    assert report["entries"][0]["rule"] == "sin-regla-reconocida"


def test_m04_four_classes_are_closed_and_fifth_is_rejected(tmp_path: Path):
    """The four classes are accepted and an invented fifth class is rejected."""

    roots = [
        guard.Candidate(tmp_path / "co", "co"),
        guard.Candidate(tmp_path / "sandbox", "sandbox"),
        guard.Candidate(tmp_path / "delivery", "delivery"),
        guard.Candidate(tmp_path / "decision", "decision"),
    ]
    for candidate in roots:
        candidate.path.mkdir()
    report = guard.census(roots, pipeline="vuelo-test")
    assert {entry["class"] for entry in report["entries"]} == set(guard.CLASSES)
    report["entries"][0]["class"] = "QUARANTINE"
    with pytest.raises(ValueError, match="lista cerrada"):
        guard.validate_report(report)


def test_ventana_temporal_excludes_old_co_and_worktree(tmp_path: Path, monkeypatch):
    """The pipeline state window excludes candidates created before it.

    Before: two CO/worktree candidates have synthetic creation times around a
    timezone-aware ``created_at`` in state.json.
    During: apply the production temporal filter with the stat seam patched.
    After: only candidates at or after the state timestamp enter the photo.
    """

    created_at = datetime.now(timezone.utc)
    _write_pipeline_state(tmp_path, "window", created_at)
    old_co = tmp_path / "co-old"
    new_co = tmp_path / "co-new"
    old_worktree = tmp_path / "old-worktree"
    new_worktree = tmp_path / "new-worktree"
    for path in (old_co, new_co, old_worktree, new_worktree):
        path.mkdir()
    candidates = [
        guard.Candidate(old_co, "co"),
        guard.Candidate(new_co, "co"),
        guard.Candidate(old_worktree, "worktree"),
        guard.Candidate(new_worktree, "worktree"),
    ]
    creation = {
        old_co.resolve(): created_at.timestamp() - 1,
        new_co.resolve(): created_at.timestamp() + 1,
        old_worktree.resolve(): created_at.timestamp() - 1,
        new_worktree.resolve(): created_at.timestamp() + 1,
    }
    monkeypatch.setattr(guard, "_creation_time", lambda path: creation[path.resolve()])
    window = guard._pipeline_created_at(tmp_path, "window")
    selected = guard.filter_candidates_by_window(candidates, created_after=window)
    assert {candidate.path for candidate in selected} == {new_co, new_worktree}


def test_state_json_ausente_no_verificable(tmp_path: Path):
    """A missing durable state cannot produce a GREEN census.

    Before: project and motor roots exist but the pipeline state is absent.
    During: invoke the real guard subprocess with all three CLI flags.
    After: the guard emits NO_VERIFICABLE and a non-zero rc.
    """

    proc = _run(
        sys.executable,
        str(ROOT / "scripts" / "flight" / "check_pipeline_residues.py"),
        "--project-root",
        str(tmp_path),
        "--motor-root",
        str(tmp_path),
        "--pipeline",
        "missing-state",
    )
    assert proc.returncode != 0
    assert "VERDICT: NO_VERIFICABLE" in proc.stdout


def test_git_worktree_discovery_failure_is_no_verificable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Git discovery failure cannot be reported as an empty clean census.

    Before: a valid pipeline window exists, but the Git executable is absent.
    During: invoke the real guard entry point with the discovery dependency
    unavailable.
    After: ``main`` emits ``NO_VERIFICABLE`` and returns a non-zero code.
    """

    _write_pipeline_state(tmp_path, "git-missing", datetime.now(timezone.utc))
    monkeypatch.setattr(guard.shutil, "which", lambda _name: None)

    rc = guard.main(
        [
            "--project-root",
            str(tmp_path),
            "--motor-root",
            str(tmp_path),
            "--pipeline",
            "git-missing",
        ]
    )

    captured = capsys.readouterr()
    assert rc != 0
    assert "VERDICT: NO_VERIFICABLE" in captured.out
    assert "VERDICT: GREEN" not in captured.out


def test_delivery_ancla_motor_root(tmp_path: Path):
    """The short delivery tree is anchored to motor_root, not project_root.

    Before: motor_root is under a synthetic ``w`` directory while project_root
    is elsewhere, matching the real motor/destination topology.
    During: discover candidates with a valid temporal window.
    After: the motor_root is emitted as a delivery candidate.
    """

    project = tmp_path / "destination"
    motor = tmp_path / "w" / "i754"
    project.mkdir()
    motor.mkdir(parents=True)
    _init_git_repository(motor)
    candidates = guard.discover_candidates(
        project, motor, created_after=datetime.now(timezone.utc).timestamp()
    )
    assert guard.Candidate(motor, "delivery") in candidates


@pytest.mark.parametrize("registry_status", ["ACTIVA", "ASENTADA", None])
def test_delivery_precedes_worktree_on_real_git_topology(
    tmp_path: Path, registry_status: str | None
):
    """The short delivery root stays conserved on a real implantador worktree.

    Before: a real Git checkout under ``w`` is on an ``implantador/*`` branch;
    the optional project registry may mark it active, settled, or be absent.
    During: discover and census the actual porcelain worktree records.
    After: the motor path is classified through the delivery rule in every
    registry state, independently of liveness.
    """

    project = tmp_path / "destination"
    motor = tmp_path / "w" / "i754"
    project.mkdir()
    motor.mkdir(parents=True)
    _run("git", "init", str(motor)).check_returncode()
    _run("git", "-C", str(motor), "config", "user.name", "test").check_returncode()
    _run(
        "git", "-C", str(motor), "config", "user.email", "test@example.invalid"
    ).check_returncode()
    (motor / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _run("git", "-C", str(motor), "add", "tracked.txt").check_returncode()
    _run("git", "-C", str(motor), "commit", "-m", "initial").check_returncode()
    _run("git", "-C", str(motor), "branch", "-M", "implantador/test").check_returncode()

    if registry_status is not None:
        registry = (
            project / ".agent" / "runtime" / "flight" / "f1" / "session_registry.json"
        )
        registry.parent.mkdir(parents=True)
        registry.write_text(
            json.dumps(
                {"sessions": [{"worktree": str(motor), "status": registry_status}]}
            ),
            encoding="utf-8",
        )

    candidates = [
        candidate
        for candidate in guard.discover_candidates(project, motor, created_after=0)
        if candidate.path.resolve() == motor.resolve()
    ]
    active, available = guard._session_registry_state(project)
    report = guard.census(
        candidates,
        pipeline="delivery-topology",
        live_worktrees=active,
        session_registry_available=available,
    )

    entries = [
        entry for entry in report["entries"] if entry["path"] == str(motor.resolve())
    ]
    assert len(entries) == 1
    assert entries[0]["class"] == "CONSERVAR"
    assert entries[0]["rule"] == "respaldo-unico-entrega"


def test_worktree_vivo_no_es_borrar(tmp_path: Path):
    """An ACTIVA registry entry changes a worktree from BORRAR to CONSERVAR.

    Before: a worktree candidate and a readable session registry share the
    same resolved path.
    During: pass that active path through the production census classifier.
    After: the entry is CONSERVAR with the ticket-vivo rule.
    """

    worktree = tmp_path / "triaje-live"
    worktree.mkdir()
    project = tmp_path / "destination"
    registry = (
        project / ".agent" / "runtime" / "flight" / "f1" / "session_registry.json"
    )
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps({"sessions": [{"worktree": str(worktree), "status": "ACTIVA"}]}),
        encoding="utf-8",
    )
    active, available = guard._session_registry_state(project)
    report = guard.census(
        [guard.Candidate(worktree, "worktree")],
        pipeline="live",
        live_worktrees=active,
        session_registry_available=available,
    )
    assert report["entries"][0]["class"] == "CONSERVAR"
    assert report["entries"][0]["rule"] == "ticket-vivo-session-registry"


def test_registro_ausente_es_decision_usuario(tmp_path: Path):
    """Missing session registries fail closed to DECISION_USUARIO.

    Before: a worktree candidate has no legible session_registry.json under the
    project root.
    During: classify it with the registry availability flag from discovery.
    After: the candidate is not silently marked BORRAR.
    """

    worktree = tmp_path / "triaje-unregistered"
    worktree.mkdir()
    active, available = guard._session_registry_state(tmp_path / "destination")
    report = guard.census(
        [guard.Candidate(worktree, "worktree")],
        pipeline="unregistered",
        live_worktrees=active,
        session_registry_available=available,
    )
    assert available is False
    assert report["entries"][0]["class"] == "DECISION_USUARIO"


@pytest.mark.parametrize(
    "case",
    ["pausada", "activa", "parada", "pausada_sin_arbol", "activada"],
    ids=["pausada", "activa", "parada", "pausada_sin_arbol", "activada"],
)
def test_599e_e07_pausada_se_conserva_en_el_cierre(tmp_path: Path, case: str) -> None:
    """Before: a worktree registry row has one of the lifecycle statuses.
    During: pass its registry-derived path through the production census.
    After: ACTIVA and PAUSADA conserve; PARADA and non-exact statuses delete.
    """
    worktree = tmp_path / "triaje-live"
    worktree.mkdir()
    project = tmp_path / "destination"
    registry = (
        project / ".agent" / "runtime" / "flight" / "f1" / "session_registry.json"
    )
    registry.parent.mkdir(parents=True)
    status = {
        "pausada": "PAUSADA",
        "activa": "ACTIVA",
        "parada": "PARADA",
        "pausada_sin_arbol": "PAUSADA",
        "activada": "ACTIVADA",
    }[case]
    row: dict[str, object] = {"worktree": str(worktree), "status": status}
    if case == "pausada_sin_arbol":
        row.pop("worktree")
    registry.write_text(json.dumps({"sessions": [row]}), encoding="utf-8")
    active, available = guard._session_registry_state(project)
    assert available is True
    report = guard.census(
        [guard.Candidate(worktree, "worktree")],
        pipeline="live",
        live_worktrees=active,
        session_registry_available=available,
    )
    entry = report["entries"][0]
    expected = "CONSERVAR" if case in ("pausada", "activa") else "BORRAR"
    assert entry["class"] == expected
    if expected == "CONSERVAR":
        assert entry["rule"] == "ticket-vivo-session-registry"
        assert entry["reason"] == "worktree citado por una sesion ACTIVA o en PAUSADA"


def test_performance_sin_lectura_de_contenido(tmp_path: Path, monkeypatch):
    """Structural manifests do not read large worktree file contents.

    Before: a synthetic worktree contains fifty large files.
    During: forbid Path.read_bytes and build its census entry.
    After: census succeeds, proving the directory path uses stat metadata only.
    """

    worktree = tmp_path / "large-worktree"
    worktree.mkdir()
    payload = "x" * (256 * 1024)
    for index in range(50):
        (worktree / f"large-{index}.dat").write_text(payload, encoding="utf-8")

    def fail_read_bytes(_path: Path) -> bytes:
        raise AssertionError("worktree manifest must not read file bytes")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    report = guard.census(
        [guard.Candidate(worktree, "worktree")], pipeline="large-files"
    )
    assert report["status"] == "LIMPIO"
    assert len(report["entries"][0]["manifest"]) == 50


def test_reparse_point_is_omitted_from_structural_manifest(tmp_path: Path, monkeypatch):
    """A reparse-point child is omitted rather than followed.

    Before: a synthetic worktree has a normal file and a directory marked by a
    patched p7_common reparse detector.
    During: build the structural manifest through the production census path.
    After: the marked subtree is absent from the manifest and no bytes are read.
    """

    worktree = tmp_path / "worktree"
    junction = worktree / "shared-venv-junction"
    worktree.mkdir()
    junction.mkdir()
    (junction / "foreign.dat").write_text("foreign", encoding="utf-8")
    (worktree / "owned.dat").write_text("owned", encoding="utf-8")
    real_detector = guard.p7_common.is_reparse_or_link
    monkeypatch.setattr(
        guard.p7_common,
        "is_reparse_or_link",
        lambda path: real_detector(path) or Path(path).resolve() == junction.resolve(),
    )
    report = guard.census([guard.Candidate(worktree, "worktree")], pipeline="reparse")
    rels = {row["rel"] for row in report["entries"][0]["manifest"]}
    assert rels == {"owned.dat"}


def test_m17_wiring_and_real_receipt_probe_fail_when_l2_is_deleted(tmp_path: Path):
    """The existing wiring gate sees the guard and the declared probe sees absent L2."""

    wiring = _run(sys.executable, "scripts/check_guard_wiring.py")
    assert wiring.returncode == 0, wiring.stdout + wiring.stderr

    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    link = project / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({"motor_root": str(project)}), encoding="utf-8")
    sha = "a" * 40
    receipt_dir = project / ".agent" / "runtime" / "pipeline_close"
    receipt_dir.mkdir(parents=True)
    receipt_path = receipt_dir / f"receipt_project_{sha}.json"
    receipt_path.write_text(
        json.dumps(
            {
                "pipeline_complete": True,
                "sha40": sha,
                "remote_sha": "remote",
                "phases": {"L2": {"verdict": "GREEN"}},
            }
        ),
        encoding="utf-8",
    )
    receipt_path.write_text(
        json.dumps(
            {
                "pipeline_complete": True,
                "sha40": sha,
                "remote_sha": "remote",
                "phases": {},
            }
        ),
        encoding="utf-8",
    )
    probe = _run(
        sys.executable,
        "scripts/flight/check_pipeline_close_receipt.py",
        "--project-root",
        str(project),
        "--sha",
        sha,
    )
    assert probe.returncode != 0
    assert "L2 ausente" in probe.stdout


def test_m19_cli_accepts_three_flags_and_reports_verdict(tmp_path: Path):
    """The subprocess contract is explicit and rc-zero only accompanies GREEN."""

    _init_git_repository(tmp_path)
    _write_pipeline_state(tmp_path, "vuelo-test", datetime.now(timezone.utc))
    proc = _run(
        sys.executable,
        str(ROOT / "scripts" / "flight" / "check_pipeline_residues.py"),
        "--project-root",
        str(tmp_path),
        "--motor-root",
        str(tmp_path),
        "--pipeline",
        "vuelo-test",
    )
    assert proc.returncode == 0
    assert "VERDICT: GREEN" in proc.stdout
    assert sum(line.startswith("VERDICT:") for line in proc.stdout.splitlines()) == 1


def test_m19_default_phase_invokes_present_guard_instead_of_declaration(tmp_path: Path):
    """L2 dispatch uses the present guard from a synthetic motor root."""

    motor = tmp_path / "motor"
    project = tmp_path / "project"
    guard_path = motor / "scripts" / "flight" / "check_pipeline_residues.py"
    p7_path = motor / "scripts" / "flight" / "p7_common.py"
    guard_path.parent.mkdir(parents=True)
    project.mkdir()
    _init_git_repository(motor)
    shutil.copy2(ROOT / "scripts" / "flight" / "check_pipeline_residues.py", guard_path)
    shutil.copy2(ROOT / "scripts" / "flight" / "p7_common.py", p7_path)
    state_path = project / ".agent" / "runtime" / "pipeline_close" / "p1" / "state.json"
    state = cp._new_state(project, motor, "p1", state_path)
    _write_pipeline_state(project, "p1", datetime.now(timezone.utc))
    context = cp._make_context(project, motor, "p1", state_path)
    result = cp._default_phase("L2", context, state)
    assert result["verdict"] == "GREEN"
    assert result["rc"] == 0
    assert result.get("reason") != "guard-absent"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("missing", "falta el registro de pasadas"),
        ("folder", "registro de pasadas ilegible"),
        ("invalid", "registro de pasadas ilegible"),
        ("old", "la ultima pasada aplicada tiene mas de 24 h"),
        ("failed", "la ultima pasada aplicada fallo (rc=1)"),
        ("old_then_dry", "la ultima pasada aplicada tiene mas de 24 h"),
        ("dry_only", "no hay ninguna pasada aplicada"),
    ],
)
def test_480c_d07_barrido_warning_precedes_verdict(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    expected: str,
) -> None:
    """Before: a synthetic green pipeline has one parametrized barrido ledger state.
    During: invoke the guard CLI directly with the isolated ledger path.
    After: exactly one warning appears before the single GREEN verdict.
    """
    _init_git_repository(tmp_path)
    _write_pipeline_state(tmp_path, "vuelo-480c", datetime.now(timezone.utc))
    barridos = tmp_path / "barridos.jsonl"
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()
    if kind == "folder":
        barridos.mkdir()
    elif kind == "invalid":
        barridos.write_text("no-json\n", encoding="utf-8")
    elif kind == "old":
        barridos.write_text(
            json.dumps({"ts": old, "rc": 0, "aplicado": True}) + "\n",
            encoding="utf-8",
        )
    elif kind == "failed":
        barridos.write_text(
            json.dumps({"ts": recent, "rc": 1, "aplicado": True}) + "\n",
            encoding="utf-8",
        )
    elif kind == "old_then_dry":
        barridos.write_text(
            "".join(
                [
                    json.dumps({"ts": old, "rc": 0, "aplicado": True}) + "\n",
                    json.dumps({"ts": recent, "rc": 0, "aplicado": False}) + "\n",
                ]
            ),
            encoding="utf-8",
        )
    elif kind == "dry_only":
        barridos.write_text(
            json.dumps({"ts": recent, "rc": 0, "aplicado": False}) + "\n",
            encoding="utf-8",
        )
    rc = guard.main(
        [
            "--project-root",
            str(tmp_path),
            "--motor-root",
            str(tmp_path),
            "--pipeline",
            "vuelo-480c",
            "--barridos",
            str(barridos),
        ]
    )
    output = capsys.readouterr().out.splitlines()
    warnings = [line for line in output if line.startswith("AVISO:")]
    assert rc == 0
    assert warnings == [f"AVISO: barrido de worktrees: {expected}"]
    assert output.index(warnings[0]) < output.index("VERDICT: GREEN")


@pytest.mark.parametrize("kind", ["recent", "recent_then_dry_failure"])
def test_480c_d07_recent_success_has_no_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """Before: the last applied pass is recent and successful.
    During: optionally append a later dry-run failure and invoke the guard.
    After: dry-run rows do not turn a healthy applied pass into a warning.
    """
    _init_git_repository(tmp_path)
    _write_pipeline_state(tmp_path, "vuelo-480c", datetime.now(timezone.utc))
    barridos = tmp_path / "barridos.jsonl"
    recent = datetime.now(timezone.utc).isoformat()
    rows = [json.dumps({"ts": recent, "rc": 0, "aplicado": True})]
    if kind == "recent_then_dry_failure":
        rows.append(json.dumps({"ts": recent, "rc": 1, "aplicado": False}))
    barridos.write_text("\n".join(rows) + "\n", encoding="utf-8")
    assert (
        guard.main(
            [
                "--project-root",
                str(tmp_path),
                "--motor-root",
                str(tmp_path),
                "--pipeline",
                "vuelo-480c",
                "--barridos",
                str(barridos),
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "AVISO: barrido de worktrees:" not in output
    assert "VERDICT: GREEN" in output


def test_480c_d08_close_pipeline_surfaces_only_l2_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: run and resume return the same state with one L2 AVISO line.
    During: replace both pipeline dispatch functions and call the close CLI.
    After: each command emits only that AVISO on stderr and preserves rc zero.
    """
    state_path = tmp_path / "state.json"
    state = {
        "phases": {
            "L2": {
                "verdict": "GREEN",
                "output": "STATUS: LIMPIO\nAVISO: barrido de worktrees: x\nVERDICT: GREEN\n",
            }
        }
    }
    result = cp.PipelineResult(0, state_path, state)
    monkeypatch.setattr(cp, "run_pipeline", lambda **kwargs: result)
    monkeypatch.setattr(cp, "resume_pipeline", lambda **kwargs: result)
    monkeypatch.setattr(cp, "_preflight_run", lambda *_args: None)
    for command in ("run", "resume"):
        assert (
            cp.main(
                [
                    "--project-root",
                    str(tmp_path),
                    "--motor-root",
                    str(tmp_path),
                    "--pipeline",
                    "vuelo-480c",
                    command,
                ]
            )
            == 0
        )
        assert capsys.readouterr().err == "AVISO: barrido de worktrees: x\n"

    without_warning = cp.PipelineResult(
        0,
        state_path,
        {"phases": {"L2": {"output": "STATUS: LIMPIO\nVERDICT: GREEN\n"}}},
    )
    monkeypatch.setattr(cp, "run_pipeline", lambda **kwargs: without_warning)
    assert (
        cp.main(
            [
                "--project-root",
                str(tmp_path),
                "--motor-root",
                str(tmp_path),
                "--pipeline",
                "vuelo-480c",
                "run",
            ]
        )
        == 0
    )
    assert capsys.readouterr().err == ""


def test_624a_a01_lista_lenta_devuelve_los_arboles(tmp_path: Path, monkeypatch):
    """Before: Git needs 100 seconds and returns two porcelain worktrees.
    During: probe discovery with the production subprocess seam.
    After: return only the approved builder branch and prove one probe call.
    """
    import types

    first = tmp_path / "builder"
    second = tmp_path / "main"
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        timeout = kwargs.get("timeout")
        if timeout is None:
            raise AssertionError("a-01 falta timeout")
        if timeout < 100:
            raise subprocess.TimeoutExpired(args[0], timeout)
        return subprocess.CompletedProcess(
            args[0],
            0,
            stdout=(
                f"worktree {first}\nbranch refs/heads/builder/x\n"
                f"worktree {second}\nbranch refs/heads/main\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(
        guard,
        "shutil",
        types.SimpleNamespace(which=lambda _name: "git"),
    )
    monkeypatch.setattr(
        guard,
        "subprocess",
        types.SimpleNamespace(
            run=fake_run,
            TimeoutExpired=subprocess.TimeoutExpired,
            SubprocessError=subprocess.SubprocessError,
        ),
    )

    result = guard._git_worktrees(tmp_path)

    assert result == [(first, "builder/x")], f"a-01 resultado visto: {result!r}"
    assert len(calls) == 1, f"a-01 llamadas vistas: {len(calls)}"


def test_624a_a02_git_sin_respuesta_no_verificable(tmp_path: Path, monkeypatch, capsys):
    """Before: Git needs 1000 seconds for an otherwise valid close state.
    During: run the real guard entry point with a timeout-aware subprocess seam.
    After: report NO_VERIFICABLE and prove one Git probe call.
    """
    import types

    _write_pipeline_state(tmp_path, "a-02", datetime.now(timezone.utc))
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        timeout = kwargs.get("timeout")
        if timeout is None:
            raise AssertionError("a-02 falta timeout")
        if timeout < 1000:
            raise subprocess.TimeoutExpired(args[0], timeout)
        return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

    monkeypatch.setattr(
        guard,
        "shutil",
        types.SimpleNamespace(which=lambda _name: "git"),
    )
    monkeypatch.setattr(
        guard,
        "subprocess",
        types.SimpleNamespace(
            run=fake_run,
            TimeoutExpired=subprocess.TimeoutExpired,
            SubprocessError=subprocess.SubprocessError,
        ),
    )

    rc = guard.main(
        [
            "--project-root",
            str(tmp_path),
            "--motor-root",
            str(tmp_path),
            "--pipeline",
            "a-02",
            "--barridos",
            str(tmp_path / "missing-barridos.jsonl"),
        ]
    )
    output = capsys.readouterr().out

    assert rc != 0, f"a-02 rc visto: {rc}"
    assert "VERDICT: NO_VERIFICABLE" in output, f"a-02 salida vista: {output!r}"
    assert "VERDICT: GREEN" not in output, f"a-02 salida vista: {output!r}"
    assert len(calls) == 1, f"a-02 llamadas vistas: {len(calls)}"
