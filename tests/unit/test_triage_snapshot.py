"""Contract tests for the fail-closed triage snapshot helper.

Before: each runtime test creates an isolated Git repository and all helper
artifacts below ``tmp_path``. During: invoke the production CLI through the
current Python interpreter and assert real return codes, bytes, and JSON
artifacts. After: the tests leave no files outside their temporary directory
and cover the P29 rows d-01 through d-11.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "flight" / "triage_snapshot.py"
PYTHON = Path(sys.executable)


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Before: receive a fixture repo and Git arguments. During: run Git.

    After: return the complete subprocess result without masking its code.
    """
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _init_repo(tmp_path: Path) -> Path:
    """Before: receive a pytest temporary directory. During: initialize Git.

    After: return a fixture repository with local identity configured.
    """
    repo = tmp_path / "motor"
    repo.mkdir()
    result = subprocess.run(
        ["git", "-C", str(repo), "init"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    for key, value in (
        ("user.name", "triage-test"),
        ("user.email", "triage-test@example.invalid"),
    ):
        result = _run_git(repo, "config", key, value)
        assert result.returncode == 0, result.stderr
    return repo


def _commit(repo: Path, filename: str, content: str, message: str) -> str:
    """Before: receive a fixture repo and file content. During: commit it.

    After: return the complete lowercase commit SHA from the fixture repo.
    """
    (repo / filename).write_text(content, encoding="utf-8", newline="\n")
    result = _run_git(repo, "add", filename)
    assert result.returncode == 0, result.stderr
    result = _run_git(repo, "commit", "-m", message)
    assert result.returncode == 0, result.stderr
    result = _run_git(repo, "rev-parse", "HEAD")
    assert result.returncode == 0, result.stderr
    sha = result.stdout.strip()
    assert len(sha) == 40
    return sha


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Before: receive CLI arguments. During: invoke the production script.

    After: return stdout, stderr, and the real subprocess return code.
    """
    return subprocess.run(
        [str(PYTHON), str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _artifact(path: Path, motor_sha: str) -> None:
    """Before: receive an artifact path and declared SHA. During: write JSON.

    After: leave a UTF-8, LF-terminated artifact for the CLI to read.
    """
    path.write_text(
        json.dumps({"state_at_triage": {"motor": motor_sha}}) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _pin(repo: Path, path: Path) -> subprocess.CompletedProcess[str]:
    """Before: receive fixture paths. During: invoke the pin subcommand.

    After: return the real pin command result.
    """
    return _run_cli(
        "pin",
        "--motor-root",
        str(repo),
        "--pin",
        str(path),
    )


def test_d01_pin_is_full_sha_and_write_once(tmp_path: Path) -> None:
    """d-01: pin records HEAD and refuses a second write to the same path."""
    repo = _init_repo(tmp_path)
    _commit(repo, "f.txt", "A\n", "A")
    head_b = _commit(repo, "f.txt", "B\n", "B")
    pin_path = tmp_path / "pin.json"

    first = _pin(repo, pin_path)
    assert first.returncode == 0, first.stderr
    pin_bytes = pin_path.read_bytes()
    payload = json.loads(pin_bytes)
    assert payload["schema"] == "triage-snapshot-pin/v1"
    assert payload["motor_head"] == head_b
    assert len(payload["motor_head"]) == 40
    assert isinstance(payload["motor_branch"], str)

    second = _pin(repo, pin_path)
    assert second.returncode == 1
    assert "PIN_YA_EXISTE" in second.stdout + second.stderr
    assert pin_path.read_bytes() == pin_bytes
    assert sorted(p.name for p in tmp_path.glob("pin*")) == ["pin.json"]


def test_d02_pin_rejects_non_git_and_missing_root(tmp_path: Path) -> None:
    """d-02: invalid motor roots return rc 2 without creating pins."""
    non_git = tmp_path / "not-git"
    non_git.mkdir()
    missing_pin = tmp_path / "non-git-pin.json"
    missing = tmp_path / "missing"
    missing_pin_2 = tmp_path / "missing-pin.json"

    first = _pin(non_git, missing_pin)
    second = _pin(missing, missing_pin_2)

    assert first.returncode == 2
    assert second.returncode == 2
    assert not missing_pin.exists()
    assert not missing_pin_2.exists()


def test_d03_verify_resolves_full_and_short_sha_and_hashes_exact_bytes(
    tmp_path: Path,
) -> None:
    """d-03: both SHA forms seal receipts with the artifact byte hash."""
    repo = _init_repo(tmp_path)
    head = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / "pin.json"
    assert _pin(repo, pin_path).returncode == 0

    receipts: list[Path] = []
    for index, declared in enumerate((head, head[:12]), start=1):
        artifact = tmp_path / f"artifact-{index}.json"
        receipt = tmp_path / f"receipt-{index}.json"
        _artifact(artifact, declared)
        result = _run_cli(
            "verify",
            "--motor-root",
            str(repo),
            "--pin",
            str(pin_path),
            "--artifact",
            str(artifact),
            "--receipt",
            str(receipt),
        )
        assert result.returncode == 0, result.stderr
        assert "OK ATOMICO" in result.stdout
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        assert payload["schema"] == "triage-snapshot-seal/v1"
        assert payload["motor_head"] == head
        assert payload["artifact_name"] == artifact.name
        assert (
            payload["artifact_sha256"]
            == hashlib.sha256(artifact.read_bytes()).hexdigest()
        )
        receipts.append(receipt)
    assert len(receipts) == 2


def test_d04_verify_refuses_moved_head_with_diff_and_remedy(tmp_path: Path) -> None:
    """d-04: HEAD movement is a blocking seal refusal with actionable output."""
    repo = _init_repo(tmp_path)
    head_a = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / "pin.json"
    assert _pin(repo, pin_path).returncode == 0
    artifact = tmp_path / "artifact.json"
    _artifact(artifact, head_a)
    head_b = _commit(repo, "f.txt", "B\n", "B")
    receipt = tmp_path / "receipt.json"

    result = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "SEAL_REFUSED HEAD_MOVIDO" in output
    assert head_a in output and head_b in output
    assert "f.txt" in output
    for literal in (
        "NO sellar ni registrar",
        "descartar pin",
        "nuevo pin en ruta nueva",
        "re-ejecutar probes",
        "re-sellar",
    ):
        assert literal in output
    assert not receipt.exists()


def test_d05_verify_distinguishes_artifact_and_head_mismatch(tmp_path: Path) -> None:
    """d-05: artifact mismatch and HEAD mismatch have distinct rc-1 reasons."""
    repo = _init_repo(tmp_path)
    head_a = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / "pin.json"
    assert _pin(repo, pin_path).returncode == 0
    head_b = _commit(repo, "f.txt", "B\n", "B")

    artifact_b = tmp_path / "artifact-b.json"
    _artifact(artifact_b, head_b)
    result_a = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact_b),
        "--receipt",
        str(tmp_path / "receipt-a.json"),
    )
    assert result_a.returncode == 1
    assert "SEAL_REFUSED HEAD_MOVIDO" in result_a.stdout + result_a.stderr
    assert "ARTIFACT_SHA_DISTINTO_DEL_PIN" not in result_a.stdout + result_a.stderr

    _run_git(repo, "reset", "--hard", head_a)
    artifact_b = tmp_path / "artifact-b-again.json"
    _artifact(artifact_b, head_b)
    result_b = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact_b),
        "--receipt",
        str(tmp_path / "receipt-b.json"),
    )
    assert result_b.returncode == 1
    assert "SEAL_REFUSED ARTIFACT_SHA_DISTINTO_DEL_PIN" in (
        result_b.stdout + result_b.stderr
    )
    assert not (tmp_path / "receipt-b.json").exists()


@pytest.mark.parametrize(
    "case",
    (
        "pin_missing",
        "pin_broken",
        "pin_schema",
        "pin_short",
        "artifact_missing",
        "artifact_state_missing",
        "artifact_sha_unresolvable",
        "motor_not_git",
    ),
)
def test_d06_verify_invalid_inputs_fail_closed(tmp_path: Path, case: str) -> None:
    """d-06: eight invalid measurements return rc 2 and no receipt."""
    repo = _init_repo(tmp_path)
    head = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / f"{case}-pin.json"
    artifact = tmp_path / f"{case}-artifact.json"
    receipt = tmp_path / f"{case}-receipt.json"
    motor_root = repo

    if case == "pin_missing":
        _artifact(artifact, head)
    elif case == "pin_broken":
        pin_path.write_text("{broken", encoding="utf-8")
        _artifact(artifact, head)
    elif case == "pin_schema":
        pin_path.write_text(
            json.dumps({"schema": "wrong", "motor_head": head}) + "\n",
            encoding="utf-8",
        )
        _artifact(artifact, head)
    elif case == "pin_short":
        pin_path.write_text(
            json.dumps({"schema": "triage-snapshot-pin/v1", "motor_head": head[:7]})
            + "\n",
            encoding="utf-8",
        )
        _artifact(artifact, head)
    elif case == "artifact_missing":
        assert _pin(repo, pin_path).returncode == 0
    elif case == "artifact_state_missing":
        assert _pin(repo, pin_path).returncode == 0
        artifact.write_text(json.dumps({"other": True}) + "\n", encoding="utf-8")
    elif case == "artifact_sha_unresolvable":
        assert _pin(repo, pin_path).returncode == 0
        _artifact(artifact, "f" * 40)
    else:
        assert _pin(repo, pin_path).returncode == 0
        _artifact(artifact, head)
        motor_root = tmp_path / "not-git"
        motor_root.mkdir()

    result = _run_cli(
        "verify",
        "--motor-root",
        str(motor_root),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert not receipt.exists()


def test_d07_verify_writes_only_success_receipt_and_preserves_inputs(
    tmp_path: Path,
) -> None:
    """d-07: verify is read-only except for an optional success receipt."""
    repo = _init_repo(tmp_path)
    head_a = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / "pin.json"
    artifact = tmp_path / "artifact.json"
    assert _pin(repo, pin_path).returncode == 0
    _artifact(artifact, head_a)
    pin_bytes = pin_path.read_bytes()
    artifact_bytes = artifact.read_bytes()

    before = set(tmp_path.glob("receipt-*.json"))
    no_receipt = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
    )
    assert no_receipt.returncode == 0, no_receipt.stderr
    assert set(tmp_path.glob("receipt-*.json")) == before

    success_receipt = tmp_path / "receipt-success.json"
    success = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(success_receipt),
    )
    assert success.returncode == 0, success.stderr
    assert success_receipt.exists()

    head_b = _commit(repo, "f.txt", "B\n", "B")
    _artifact(artifact, head_b)
    rejected_receipt = tmp_path / "receipt-rejected.json"
    rejected = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(rejected_receipt),
    )
    assert rejected.returncode == 1
    assert not rejected_receipt.exists()
    assert pin_path.read_bytes() == pin_bytes
    assert artifact.read_bytes() != artifact_bytes


def test_d08_audit_allows_head_to_advance_and_does_not_write(tmp_path: Path) -> None:
    """d-08: audit validates the sealed snapshot, not today's HEAD."""
    repo = _init_repo(tmp_path)
    head_a = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / "pin.json"
    artifact = tmp_path / "artifact.json"
    receipt = tmp_path / "receipt.json"
    assert _pin(repo, pin_path).returncode == 0
    _artifact(artifact, head_a)
    verify = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    assert verify.returncode == 0, verify.stderr
    _commit(repo, "f.txt", "C\n", "C")
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    audit = _run_cli(
        "audit",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    after = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    assert audit.returncode == 0, audit.stderr
    assert "OK AUDIT" in audit.stdout
    assert after == before


def test_d09_audit_reports_first_mismatch_and_missing_receipt(tmp_path: Path) -> None:
    """d-09: audit uses the fixed schema/state/head/name/hash order."""
    repo = _init_repo(tmp_path)
    head_a = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / "pin.json"
    artifact = tmp_path / "artifact.json"
    receipt = tmp_path / "receipt.json"
    assert _pin(repo, pin_path).returncode == 0
    _artifact(artifact, head_a)
    assert (
        _run_cli(
            "verify",
            "--motor-root",
            str(repo),
            "--pin",
            str(pin_path),
            "--artifact",
            str(artifact),
            "--receipt",
            str(receipt),
        ).returncode
        == 0
    )
    original_artifact = artifact.read_bytes()
    original_receipt = json.loads(receipt.read_text(encoding="utf-8"))

    artifact.write_bytes(original_artifact + b" ")
    changed = _run_cli(
        "audit",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    assert changed.returncode == 1
    assert "artifact_sha256" in changed.stdout + changed.stderr

    receipt.write_text(
        json.dumps({**original_receipt, "motor_head": "f" * 40}) + "\n",
        encoding="utf-8",
    )
    wrong_motor = _run_cli(
        "audit",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    assert wrong_motor.returncode == 1
    assert "motor_head" in wrong_motor.stdout + wrong_motor.stderr

    _commit(repo, "g.txt", "B\n", "B")
    head_b = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
    _artifact(artifact, head_b)
    receipt.write_text(json.dumps(original_receipt) + "\n", encoding="utf-8")
    wrong_state = _run_cli(
        "audit",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    assert wrong_state.returncode == 1
    assert "state_at_triage.motor" in wrong_state.stdout + wrong_state.stderr

    receipt.unlink()
    missing = _run_cli(
        "audit",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
        "--receipt",
        str(receipt),
    )
    assert missing.returncode == 2
    assert not receipt.exists()


def test_d10_prompts_wire_pin_verify_audit_and_fail_closed_literals() -> None:
    """d-10: all three versioned prompts contain their required commands."""
    bootstrap = (
        PROJECT_ROOT / "prompts" / "orchestrator_session_bootstrap_design.md"
    ).read_text(encoding="utf-8")
    backlog = (PROJECT_ROOT / "prompts" / "backlog_triage.md").read_text(
        encoding="utf-8"
    )
    close = (
        PROJECT_ROOT / "prompts" / "orchestrator_session_close_full_audit_design.md"
    ).read_text(encoding="utf-8")

    assert "triage_snapshot.py pin" in bootstrap
    assert "triage_snapshot.py verify" in bootstrap
    assert "triage_snapshot.py pin" in backlog
    assert "triage_snapshot.py verify" in backlog
    assert "EXTERNAL_WRITE_DETECTED" in backlog
    assert "triage_snapshot.py audit" in close
    assert "SNAPSHOT_ROTO" in close
    for literal in (
        "NO anadir fila a INDEX.md",
        "pin nuevo en ruta nueva",
        "re-ejecutar los probes",
    ):
        assert literal in bootstrap


def test_d11_verify_is_strict_while_consumption_regression_stays_warn_only(
    tmp_path: Path,
) -> None:
    """d-11: the new seal rejection is rc 1, separate from the legacy WARN."""
    repo = _init_repo(tmp_path)
    head_a = _commit(repo, "f.txt", "A\n", "A")
    pin_path = tmp_path / "pin.json"
    artifact = tmp_path / "artifact.json"
    assert _pin(repo, pin_path).returncode == 0
    _artifact(artifact, head_a)
    _commit(repo, "f.txt", "B\n", "B")
    result = _run_cli(
        "verify",
        "--motor-root",
        str(repo),
        "--pin",
        str(pin_path),
        "--artifact",
        str(artifact),
    )
    assert result.returncode == 1
    assert "SEAL_REFUSED HEAD_MOVIDO" in result.stdout + result.stderr

    validator = (PROJECT_ROOT / "scripts" / "validate_batch_dag.py").read_text(
        encoding="utf-8"
    )
    assert "WARN (re-verificar premisas), NUNCA bloquea" in validator
    regression = (
        PROJECT_ROOT / "tests" / "unit" / "test_validate_batch_dag.py"
    ).read_text(encoding="utf-8")
    assert "def test_head_sha_mismatch_warns_but_passes" in regression
    assert "def test_051f_real_but_older_sha_still_warns_staleness" in regression
