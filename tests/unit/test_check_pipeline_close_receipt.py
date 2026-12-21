from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from scripts.flight import check_pipeline_close_receipt as receipt


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def _init_repo(path: Path) -> None:
    """A minimal, committed Git checkout: DoD5 (239aa) compares repositories
    by their commondir, which only exists once a checkout has a real
    ``.git``."""
    path.mkdir(parents=True, exist_ok=True)
    assert _git(path, "init", "-q", "-b", "main").returncode == 0
    assert _git(path, "config", "user.name", "test").returncode == 0
    assert _git(path, "config", "user.email", "test@example.invalid").returncode == 0
    (path / "README").write_text("x\n", encoding="utf-8")
    assert _git(path, "add", "README").returncode == 0
    assert _git(path, "commit", "-q", "-m", "init").returncode == 0


def _write_receipt(
    root: Path, sha: str = "a" * 40, *, motor_sha: str | None = None
) -> Path:
    """DoD1 (239aa): in a destination receipt S tests the motor's own SHA,
    distinct from the pushed ``sha``; callers that verify a motor's own
    receipt (``repo == motor_root``) leave ``motor_sha`` unset so S keeps
    testing ``sha`` like PS and PP, matching what the real writer
    (``check_presuite.py::_receipt``) produces for each case."""
    motor_sha = motor_sha if motor_sha is not None else sha
    phases = {
        "K": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:01:00+00:00",
            "sha256": "k",
        },
        "L1": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:01:01+00:00",
            "finished_at": "2026-01-01T00:02:00+00:00",
            "sha256": "l",
        },
        "PS": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:02:01+00:00",
            "finished_at": "2026-01-01T00:03:00+00:00",
            "sha256": "p",
            "sha": sha,
        },
        "S": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:03:01+00:00",
            "finished_at": "2026-01-01T00:04:00+00:00",
            "sha256": "s",
            "tested_sha": motor_sha,
        },
        "PP": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:04:01+00:00",
            "finished_at": "2026-01-01T00:05:00+00:00",
            "sha256": "q",
            "tested_sha": sha,
        },
    }
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_{root.name}_{sha}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "sha40": sha,
                "remote_sha": "b" * 40,
                "motor_sha": motor_sha,
                "verdict": "PASS",
                "phases": phases,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_verify_rejects_missing_receipt_and_accepts_valid_receipt(
    tmp_path: Path,
) -> None:
    sha = "a" * 40
    assert not receipt.verify(tmp_path, sha, tmp_path).ok
    _write_receipt(tmp_path, sha)
    assert receipt.verify(tmp_path, sha, tmp_path).ok


def test_verify_accepts_declared_k_l2_only_with_live_complete_metadata(
    tmp_path: Path,
) -> None:
    sha = "a" * 40
    pipeline_id = "p398b"
    k = _write_declaration(tmp_path, pipeline_id, "K", sha)
    l2 = _write_declaration(tmp_path, pipeline_id, "L2", sha)
    path = _write_receipt(tmp_path, sha)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["pipeline_id"] = pipeline_id
    data["phases"]["K"] = {
        "verdict": "DECLARADO",
        "rc": 0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:01:00+00:00",
        "sha256": "k",
        "declaration": k,
    }
    data["phases"]["L2"] = {
        "verdict": "DECLARADO",
        "rc": 0,
        "started_at": "2026-01-01T00:05:01+00:00",
        "finished_at": "2026-01-01T00:06:00+00:00",
        "sha256": "l2",
        "declaration": l2,
    }
    path.write_text(json.dumps(data), encoding="utf-8")

    assert receipt.verify(tmp_path, sha, tmp_path).ok

    for phase in ("K", "L2"):
        for field in ("artifact_path", "sha256", "user_message_id", "expires_at"):
            broken = json.loads(path.read_text(encoding="utf-8"))
            broken["phases"][phase]["declaration"].pop(field)
            path.write_text(json.dumps(broken), encoding="utf-8")
            result = receipt.verify(tmp_path, sha, tmp_path)
            assert not result.ok, (phase, field)
            assert field in result.reason
            path.write_text(json.dumps(data), encoding="utf-8")

    broken = json.loads(path.read_text(encoding="utf-8"))
    broken["phases"]["K"]["verdict"] = "GREEN"
    path.write_text(json.dumps(broken), encoding="utf-8")
    assert not receipt.verify(tmp_path, sha, tmp_path).ok

    broken["phases"]["K"]["verdict"] = "DECLARADO"
    broken["phases"]["K"]["declaration"]["artifact_path"] = str(
        tmp_path / "outside.json"
    )
    path.write_text(json.dumps(broken), encoding="utf-8")
    assert not receipt.verify(tmp_path, sha, tmp_path).ok


def test_verify_rejects_pass_for_k_or_l2(tmp_path: Path) -> None:
    sha = "a" * 40
    path = _write_receipt(tmp_path, sha)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["pipeline_id"] = "p398b"
    data["phases"]["L2"] = {
        "verdict": "GREEN",
        "rc": 0,
        "started_at": "2026-01-01T00:05:01+00:00",
        "finished_at": "2026-01-01T00:06:00+00:00",
        "sha256": "l2",
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    for phase in ("K", "L2"):
        mutated = json.loads(json.dumps(data))
        mutated["phases"][phase]["verdict"] = "PASS"
        path.write_text(json.dumps(mutated), encoding="utf-8")
        result = receipt.verify(tmp_path, sha, tmp_path)
        assert not result.ok
        assert phase in result.reason


def test_verify_rejects_declared_verdict_for_non_declarable_phase(
    tmp_path: Path,
) -> None:
    sha = "a" * 40
    path = _write_receipt(tmp_path, sha)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["phases"]["S"]["verdict"] = "DECLARADO"
    path.write_text(json.dumps(data), encoding="utf-8")

    result = receipt.verify(tmp_path, sha, tmp_path)

    assert not result.ok
    assert "S" in result.reason


def test_verify_ensayo_allows_missing_final_receipt(tmp_path: Path) -> None:
    result = receipt.verify(tmp_path, "a" * 40, tmp_path, ensayo=True)
    assert result.ok
    assert "ensayo" in result.reason.lower()


def test_verify_rejects_sha_mismatch(tmp_path: Path) -> None:
    sha = "a" * 40
    _write_receipt(tmp_path, sha)
    path = next(
        (tmp_path / ".agent" / "runtime" / "pipeline_close").glob("receipt_*.json")
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    data["phases"]["S"]["tested_sha"] = "c" * 40
    path.write_text(json.dumps(data), encoding="utf-8")
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert "sha" in result.reason.lower()


def _receipt_data(root: Path, sha: str = "a" * 40) -> dict:
    path = _write_receipt(root, sha)
    return json.loads(path.read_text(encoding="utf-8"))


def _write_receipt_data(root: Path, sha: str, data: dict) -> Path:
    path = next((root / receipt.PIPELINE_CLOSE).glob(f"receipt_*_{sha}.json"))
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_declaration(root: Path, pipeline_id: str, phase: str, sha: str) -> dict:
    payload = {
        "schema": "pipeline-phase-declaration-v1",
        "pipeline_id": pipeline_id,
        "phase": phase,
        "verdict": "DECLARADO",
        "target_guard": {
            "K": "check_retro_p13.py",
            "L2": "check_pipeline_residues.py",
        }[phase],
        "target_sha": sha,
        "reason": "decision humana trazable",
        "user_message_id": "4d00825b-04bb-41b1-a450-50f428d579e2",
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    payload["sha256"] = hashlib.sha256(canonical).hexdigest()
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / pipeline_id
        / "declarations"
        / f"{phase}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return payload | {"artifact_path": str(path.resolve())}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (("K", "finished_at"), ("PS", "finished_at")),
        (("PS", "finished_at"), ("S", "started_at")),
        (("S", "started_at"), ("S", "finished_at")),
        (("S", "finished_at"), ("PP", "finished_at")),
    ],
)
def test_verify_rejects_each_temporal_link_independently(
    tmp_path: Path, left: tuple[str, str], right: tuple[str, str]
) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["phases"][right[0]][right[1]] = data["phases"][left[0]][left[1]]
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert "orden temporal invalido" in result.reason


@pytest.mark.parametrize("phase", ["PS", "S", "PP"])
def test_verify_rejects_each_sha_link(phase: str, tmp_path: Path) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    field = "sha" if phase == "PS" else "tested_sha"
    data["phases"][phase][field] = "c" * 40
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert f"SHA no coincide en {phase}" in result.reason


@pytest.mark.parametrize("phase", ["K", "L1", "PS", "S", "PP"])
def test_verify_rejects_missing_verdict_for_every_phase(
    phase: str, tmp_path: Path
) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    del data["phases"][phase]["verdict"]
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert f"veredicto ausente para {phase}" in result.reason


@pytest.mark.parametrize("phase", ["K", "L1", "PS", "S", "PP"])
def test_verify_rejects_failed_verdict_for_every_phase(
    phase: str, tmp_path: Path
) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["phases"][phase]["verdict"] = "FAIL"
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert f"veredicto invalido para {phase}" in result.reason


@pytest.mark.parametrize("phase", ["K", "L1", "PS", "S", "PP"])
def test_verify_rejects_nonzero_rc_for_every_phase(phase: str, tmp_path: Path) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["phases"][phase]["rc"] = 1
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert f"rc invalido para {phase}" in result.reason


def test_verify_rejects_failed_global_verdict(tmp_path: Path) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["verdict"] = "FAIL"
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert "veredicto global invalido" in result.reason


def test_verify_rejects_complete_red_receipt(tmp_path: Path) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["verdict"] = "FAIL"
    for phase in data["phases"].values():
        phase["verdict"] = "FAIL"
        phase["rc"] = 1
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok


def test_ensayo_still_rejects_broken_present_receipt(tmp_path: Path) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["phases"]["S"]["tested_sha"] = "c" * 40
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path, ensayo=True)
    assert not result.ok
    assert "sha" in result.reason.lower()


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (("K", "finished_at"), ("PS", "finished_at")),
        (("PS", "finished_at"), ("S", "started_at")),
        (("S", "started_at"), ("S", "finished_at")),
        (("S", "finished_at"), ("PP", "finished_at")),
    ],
)
def test_ensayo_rejects_each_broken_temporal_link(
    tmp_path: Path, left: tuple[str, str], right: tuple[str, str]
) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["phases"][right[0]][right[1]] = data["phases"][left[0]][left[1]]
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path, ensayo=True)
    assert not result.ok
    assert "orden temporal invalido" in result.reason


@pytest.mark.parametrize("phase", ["K", "L1", "PS", "S", "PP"])
@pytest.mark.parametrize(
    "mutation", ["missing_verdict", "failed_verdict", "nonzero_rc"]
)
def test_ensayo_rejects_broken_phase_verdict_or_rc(
    tmp_path: Path, phase: str, mutation: str
) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    if mutation == "missing_verdict":
        del data["phases"][phase]["verdict"]
    elif mutation == "failed_verdict":
        data["phases"][phase]["verdict"] = "FAIL"
    else:
        data["phases"][phase]["rc"] = 1
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path, ensayo=True)
    assert not result.ok


def test_destination_link_passes_when_motor_checkout_is_a_different_worktree_of_the_same_repo(
    tmp_path: Path,
) -> None:
    """DoD5 (239aa): rojo sobre c2099d006. CO-340 midio el link REAL de un
    destino en vuelo: ``motor_root`` (``C:/w/v26b``) y ``motor_checkout``
    (``orquestadora-3-vuelo-20261026b``) son dos *worktrees* DISTINTOS de
    la MISMA repo (confirmado: mismo ``commondir``). Comparar las rutas
    rechazaria ese push legitimo; comparar el repositorio via su commondir
    no."""
    primary = tmp_path / "motor-primary"
    _init_repo(primary)
    worktree = tmp_path / "motor-worktree"
    assert _git(primary, "worktree", "add", str(worktree), "-b", "wt").returncode == 0
    destination = tmp_path / "destination"
    destination.mkdir()
    sha = "a" * 40
    _write_receipt(destination, sha, motor_sha="d" * 40)
    link = destination / receipt.LINK_PATH
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_checkout": str(worktree.resolve())}), encoding="utf-8"
    )
    result = receipt.verify(destination, sha, primary)
    assert result.ok, result.reason


def test_destination_link_fails_for_a_genuinely_different_motor_repo(
    tmp_path: Path,
) -> None:
    """DoD5 (239aa): sigue existiendo un motor equivocado que falla: dos
    repos Git independientes (sin commondir compartido, cada una un
    checkout valido por si misma) no pasan."""
    motor = tmp_path / "motor"
    other = tmp_path / "other-repo"
    _init_repo(motor)
    _init_repo(other)
    destination = tmp_path / "destination"
    destination.mkdir()
    sha = "a" * 40
    _write_receipt(destination, sha, motor_sha="d" * 40)
    link = destination / receipt.LINK_PATH
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_checkout": str(other.resolve())}), encoding="utf-8"
    )
    result = receipt.verify(destination, sha, motor)
    assert not result.ok
    assert "motor_checkout no coincide" in result.reason


def test_ensayo_still_rejects_a_genuinely_different_motor_repo(
    tmp_path: Path,
) -> None:
    """DoD5 (239aa): el chequeo del link del destino tambien aplica bajo
    ``ensayo`` (PS2/PP antes de escribir el recibo final), no solo en el
    recibo cerrado."""
    motor = tmp_path / "motor"
    other = tmp_path / "other-repo"
    _init_repo(motor)
    _init_repo(other)
    destination = tmp_path / "destination"
    destination.mkdir()
    sha = "a" * 40
    _write_receipt(destination, sha, motor_sha="d" * 40)
    link = destination / receipt.LINK_PATH
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_checkout": str(other.resolve())}), encoding="utf-8"
    )
    result = receipt.verify(destination, sha, motor, ensayo=True)
    assert not result.ok
    assert "motor_checkout no coincide" in result.reason


def test_destination_link_is_required_when_repo_is_not_motor(tmp_path: Path) -> None:
    motor = tmp_path / "motor"
    destination = tmp_path / "destination"
    motor.mkdir()
    destination.mkdir()
    sha = "a" * 40
    _write_receipt(destination, sha)
    result = receipt.verify(destination, sha, motor)
    assert not result.ok
    assert "ausente" in result.reason


def _destination_fixture(tmp_path: Path, *, destino_sha: str, motor_sha: str) -> Path:
    motor = tmp_path / "motor"
    destination = tmp_path / "destination"
    _init_repo(motor)
    destination.mkdir()
    _write_receipt(destination, destino_sha, motor_sha=motor_sha)
    link = destination / receipt.LINK_PATH
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_checkout": str(motor.resolve())}), encoding="utf-8"
    )
    return destination


def test_verify_accepts_realistic_destination_receipt(tmp_path: Path) -> None:
    """DoD1 (239aa): PS y PP acreditan el SHA del destino empujado; S acredita
    el SHA del motor (campo ``motor_sha`` del recibo, no el pushed sha)."""
    destino_sha = "a" * 40
    motor_sha = "d" * 40
    destination = _destination_fixture(
        tmp_path, destino_sha=destino_sha, motor_sha=motor_sha
    )
    result = receipt.verify(destination, destino_sha, tmp_path / "motor")
    assert result.ok, result.reason


def test_verify_rejects_destination_s_tested_sha_mismatch_with_motor_sha(
    tmp_path: Path,
) -> None:
    """DoD2 (239aa): control positivo del mutante "quitar la comparacion de
    S" -- si S.tested_sha no coincide con el motor_sha del recibo, falla
    nombrando S, incluso siendo un recibo de destino valido en todo lo
    demas."""
    destino_sha = "a" * 40
    motor_sha = "d" * 40
    destination = _destination_fixture(
        tmp_path, destino_sha=destino_sha, motor_sha=motor_sha
    )
    path = next(
        (destination / receipt.PIPELINE_CLOSE).glob(f"receipt_*_{destino_sha}.json")
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    data["phases"]["S"]["tested_sha"] = "e" * 40
    path.write_text(json.dumps(data), encoding="utf-8")
    result = receipt.verify(destination, destino_sha, tmp_path / "motor")
    assert not result.ok
    assert "SHA no coincide en S" in result.reason


@pytest.mark.parametrize("phase", ["PS", "PP"])
def test_verify_rejects_destination_ps_pp_sha_mismatch(
    phase: str, tmp_path: Path
) -> None:
    """DoD3 (239aa): PS y PP siguen acreditando el SHA del destino empujado,
    incluso cuando S acredita el motor_sha por separado."""
    destino_sha = "a" * 40
    motor_sha = "d" * 40
    destination = _destination_fixture(
        tmp_path, destino_sha=destino_sha, motor_sha=motor_sha
    )
    path = next(
        (destination / receipt.PIPELINE_CLOSE).glob(f"receipt_*_{destino_sha}.json")
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    field = "sha" if phase == "PS" else "tested_sha"
    data["phases"][phase][field] = "e" * 40
    path.write_text(json.dumps(data), encoding="utf-8")
    result = receipt.verify(destination, destino_sha, tmp_path / "motor")
    assert not result.ok
    assert f"SHA no coincide en {phase}" in result.reason


def test_verify_rejects_motor_repo_s_mismatch_even_with_forged_motor_sha(
    tmp_path: Path,
) -> None:
    """DoD4 (239aa): control positivo del mutante "aplicar la regla de
    destino al motor" -- en el recibo del propio motor (repo == motor_root)
    S debe seguir acreditando el SHA empujado, no el campo ``motor_sha``:
    aunque ese campo se falsifique para que coincida con un tested_sha
    erroneo, verify sigue fallando."""
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    data["phases"]["S"]["tested_sha"] = "e" * 40
    data["motor_sha"] = "e" * 40
    _write_receipt_data(tmp_path, sha, data)
    result = receipt.verify(tmp_path, sha, tmp_path)
    assert not result.ok
    assert "SHA no coincide en S" in result.reason


@pytest.mark.parametrize("phase", ["K", "L1", "PS", "S", "PP"])
def test_wired_probe_phase_mutation_is_rejected(phase: str, tmp_path: Path) -> None:
    sha = "a" * 40
    data = _receipt_data(tmp_path, sha)
    del data["phases"][phase]["verdict"]
    _write_receipt_data(tmp_path, sha, data)
    assert not receipt.verify(tmp_path, sha, tmp_path).ok


def test_cli_project_root_resolves_motor_from_destination_link(tmp_path: Path) -> None:
    motor = tmp_path / "motor"
    destination = tmp_path / "destination"
    _init_repo(motor)
    destination.mkdir()
    sha = "a" * 40
    _write_receipt(destination, sha)
    link = destination / receipt.LINK_PATH
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_root": str(motor), "motor_checkout": str(motor.resolve())}),
        encoding="utf-8",
    )
    assert receipt.main(["--project-root", str(destination), "--sha", sha]) == 0


def test_cli_without_destination_link_returns_actionable_error(
    tmp_path: Path, capsys
) -> None:
    sha = "a" * 40
    assert receipt.main(["--project-root", str(tmp_path), "--sha", sha]) == 2
    assert "no se puede resolver el motor" in capsys.readouterr().out.lower()
