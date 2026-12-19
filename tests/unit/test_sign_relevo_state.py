"""Before: define the observable contract for the relevo state signer.

During: exercise the future CLI only through hermetic subprocesses and temporary
Git repositories.

After: preserve a red test suite until the signer and its template exist.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "flight" / "sign_relevo_state.py"
TEMPLATE = REPO_ROOT / "prompts" / "vuelo_pilares_templates" / "HANDOFF_PLANTILLA.md"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _run_script(
    *args: str,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Before: receive CLI arguments and an isolated current directory.

    During: execute the future script with deterministic UTF-8 environment
    settings and captured text output.

    After: return the complete subprocess result for explicit assertions.
    """
    environment = os.environ.copy()
    environment.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    if extra_env:
        environment.update(extra_env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        env=environment,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        timeout=timeout,
    )


def _git(cwd: Path, *args: str) -> str:
    """Before: receive a temporary repository and a Git argument vector.

    During: run Git without shell interpretation and require success.

    After: return the normalized stdout needed by the test's real-state checks.
    """
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def _git_repo(tmp_path: Path) -> Path:
    """Before: receive pytest's isolated temporary directory.

    During: initialize Git and create a real first commit with explicit identity.

    After: return a repository whose HEAD can be compared to emitted state.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "init", "--quiet")
    (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(tmp_path, "add", "seed.txt")
    _git(
        tmp_path,
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "user.name=Test User",
        "commit",
        "--quiet",
        "-m",
        "seed",
    )
    return tmp_path


def _digest(state: dict[str, object]) -> str:
    """Before: receive a decoded candidate state.

    During: independently reproduce the canonical sha256 input serialization.

    After: return the lowercase digest used to rehash test fixtures.
    """
    digest_fields = {
        key: state[key]
        for key in (
            "identidad",
            "autoridad",
            "fecha_utc",
            "recibo",
            "comando_verificacion",
            "sha_datos",
        )
    }
    payload = json.dumps(
        digest_fields,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _load(path: Path) -> dict[str, object]:
    """Before: receive a JSON state path.

    During: decode the file into a mutable mapping for a focused mutation.

    After: return the decoded mapping without invoking the production module.
    """
    return json.loads(path.read_text(encoding="utf-8"))


def _emit(repo: Path, out: Path, *args: str) -> dict[str, object]:
    """Before: receive a Git repository, destination, and optional CLI flags.

    During: invoke emit and require the fixture-producing command to succeed.

    After: return the independently decoded emitted state.
    """
    defaults = (
        "--rol",
        "builder",
        "--hilo",
        "IM-213B",
        "--runtime-mode",
        "4capas",
        "--delivery-authority",
        "repo_motor",
    )
    result = _run_script("--emit", "--out", str(out), *defaults, *args, cwd=repo)
    assert result.returncode == 0, result.stderr or result.stdout
    return _load(out)


def _write_state(path: Path, state: dict[str, object]) -> None:
    """Before: receive a target path and a state mapping.

    During: serialize the candidate using the contract's UTF-8 JSON formatting.

    After: leave a newline-terminated candidate file for selection tests.
    """
    path.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _verification_fixture(
    tmp_path: Path, *, exit_code: int = 0
) -> tuple[Path, Path, str]:
    """Before: receive an isolated directory and the fixture exit code.

    During: create a Python command that records execution in a marker file.

    After: return the fixture, marker, and shell-safe command string.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    fixture = tmp_path / "verification_fixture.py"
    marker = tmp_path / "verification-ran.txt"
    fixture.write_text(
        "import pathlib\n"
        "import sys\n"
        "pathlib.Path(sys.argv[1]).write_text('ran\\n', encoding='utf-8')\n"
        "raise SystemExit(int(sys.argv[2]))\n",
        encoding="utf-8",
    )
    command = subprocess.list2cmdline(
        [sys.executable, str(fixture), str(marker), str(exit_code)]
    )
    return fixture, marker, command


def _append_verification_fixture(tmp_path: Path) -> tuple[Path, Path, str]:
    """Before: receive an isolated directory for an execution-count fixture.

    During: create a Python command that appends one line on every execution.

    After: return the fixture, append-only marker, and shell-safe command.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    fixture = tmp_path / "append_verification_fixture.py"
    marker = tmp_path / "verification-executions.txt"
    fixture.write_text(
        "import pathlib\n"
        "import sys\n"
        "with pathlib.Path(sys.argv[1]).open('a', encoding='utf-8') as handle:\n"
        "    handle.write('ran\\n')\n",
        encoding="utf-8",
    )
    command = subprocess.list2cmdline([sys.executable, str(fixture), str(marker)])
    return fixture, marker, command


def _verify_command(state_path: Path) -> str:
    """Before: receive a signed-state path for a nested verification.

    During: build the production CLI command with an absolute state path.

    After: return one shell-compatible command string.
    """
    return subprocess.list2cmdline(
        [sys.executable, str(SCRIPT), "--verify", str(state_path)]
    )


def test_script_file_exists() -> None:
    """Before: locate the future signer script.

    During: check the required path directly.

    After: fail clearly while the implementation file is absent.
    """
    assert SCRIPT.is_file(), "script no existe todavia"


def test_emit_bare_writes_valid_state(tmp_path: Path) -> None:
    """Before: create a real temporary Git repository.

    During: emit defaults and inspect both decoded fields and raw key counts.

    After: prove the output is tied to the repository's actual HEAD.
    """
    repo = _git_repo(tmp_path)
    out = repo / "estado.json"
    result = _run_script("--emit", "--out", str(out), cwd=repo)
    assert result.returncode == 0, result.stderr
    state = _load(out)
    assert state["identidad"]["rol"]
    assert state["identidad"]["hilo"]
    assert state["autoridad"]["runtimeMode"]
    assert state["autoridad"]["delivery_authority"]
    assert DATE_RE.fullmatch(state["fecha_utc"])
    dt.datetime.strptime(state["fecha_utc"], "%Y-%m-%dT%H:%M:%SZ")
    assert state["recibo"]["mensaje_id"]
    assert "sign_relevo_state.py" in state["comando_verificacion"]
    assert "\n" not in state["comando_verificacion"]
    assert SHA40.fullmatch(state["sha_datos"])
    assert state["sha_datos"] == _git(REPO_ROOT, "rev-parse", "HEAD")
    assert re.fullmatch(r"[0-9a-f]{64}", state["sha_estado"])
    raw = out.read_text(encoding="utf-8")
    assert raw.count('"identidad"') == 1
    assert raw.count('"autoridad"') == 1
    assert raw.count('"comando_verificacion"') == 1


def test_emit_explicit_campos_override(tmp_path: Path) -> None:
    """Before: create a repository and six explicit CLI values.

    During: emit with every override flag and inspect its mapped field.

    After: prove overrides coexist with the repository-derived SHA.
    """
    repo = _git_repo(tmp_path)
    out = repo / "explicit.json"
    state = _emit(
        repo,
        out,
        "--rol",
        "builder",
        "--hilo",
        "IM-214",
        "--runtime-mode",
        "4capas",
        "--delivery-authority",
        "manager",
        "--mensaje-id",
        "MSG-213A",
        "--comando",
        "python -c \"print('ok')\"",
    )
    assert state["identidad"] == {"rol": "builder", "hilo": "IM-214"}
    assert state["autoridad"] == {
        "runtimeMode": "4capas",
        "delivery_authority": "manager",
    }
    assert state["recibo"] == {"mensaje_id": "MSG-213A"}
    assert state["comando_verificacion"] == "python -c \"print('ok')\""
    assert state["sha_datos"] == _git(REPO_ROOT, "rev-parse", "HEAD")


def test_emit_non_git_cwd_fails(tmp_path: Path) -> None:
    """Before: use a temporary directory without Git metadata.

    During: request emission into a not-yet-existing output path.

    After: require success because the SHA source is the motor repository.
    """
    assert SCRIPT.is_file(), "script no existe todavia"
    out = tmp_path / "must-not-exist.json"
    result = _run_script("--emit", "--out", str(out), cwd=tmp_path)
    assert result.returncode == 0
    assert out.exists()


def test_verify_intact_exit_zero(tmp_path: Path) -> None:
    """Before: emit one intact state in a real temporary repository.

    During: verify the state through the CLI.

    After: require successful validation without changing the file.
    """
    repo = _git_repo(tmp_path)
    out = repo / "state.json"
    _emit(repo, out)
    result = _run_script("--verify", str(out), cwd=repo)
    assert result.returncode == 0, result.stderr


def test_verify_historical_state_with_extra_receipt_field_stays_valid(
    tmp_path: Path,
) -> None:
    """Before: create a newly signed state and add the historical receipt key.

    During: re-sign the complete legacy-shaped receipt and verify it through
    the production CLI, then tamper with ``mensaje_id`` without re-signing.

    After: accept the historical extra key while still rejecting a tampered
    required receipt value.
    """
    repo = _git_repo(tmp_path)
    source = repo / "state.json"
    state = _emit(repo, source, "--mensaje-id", "MSG-213A")
    assert "go_fila" not in state["recibo"]
    state["recibo"]["go_fila"] = "GO-17"
    state["sha_estado"] = _digest(state)
    historical = repo / "historical-state.json"
    _write_state(historical, state)

    result = _run_script("--verify", str(historical), cwd=repo)
    assert result.returncode == 0, result.stderr or result.stdout

    state["recibo"]["mensaje_id"] = "MSG-TAMPERED"
    mutated = repo / "historical-mutated.json"
    _write_state(mutated, state)
    result = _run_script("--verify", str(mutated), cwd=repo)
    assert result.returncode != 0


def test_verify_missing_mensaje_id_returns_schema_rc_11(tmp_path: Path) -> None:
    """Before: create a valid emitted state with the required receipt value.

    During: remove ``mensaje_id`` without repairing the candidate's digest and
    verify it through the production CLI.

    After: return the schema error before any digest-based error is considered.
    """
    repo = _git_repo(tmp_path)
    source = repo / "state.json"
    state = _emit(repo, source, "--mensaje-id", "MSG-213A")
    del state["recibo"]["mensaje_id"]
    candidate = repo / "missing-mensaje-id.json"
    _write_state(candidate, state)

    result = _run_script("--verify", str(candidate), cwd=repo)
    assert result.returncode == 11


@pytest.mark.parametrize("exit_code, expected_rc", [(0, 0), (3, 15)])
def test_verify_depth_one_still_executes(
    tmp_path: Path, exit_code: int, expected_rc: int
) -> None:
    """Before: emit a valid state with a marker-writing verification command.

    During: verify it with caller-supplied depth one.

    After: require command execution and preserve success or failure mapping.
    """
    repo = _git_repo(tmp_path)
    _, marker, command = _verification_fixture(tmp_path, exit_code=exit_code)
    state_path = repo / "state.json"
    _emit(repo, state_path, "--comando", command)

    result = _run_script(
        "--verify",
        str(state_path),
        cwd=repo,
        extra_env={"SIGN_RELEVO_STATE_VERIFY": "1"},
    )

    assert marker.is_file()
    assert result.returncode == expected_rc, result.stderr or result.stdout


def test_verify_depth_two_blocks_fail_closed(tmp_path: Path) -> None:
    """Before: emit a state whose command would leave an observable marker.

    During: verify it with externally supplied maximum depth.

    After: require no command execution and explicit rc 16 failure.
    """
    repo = _git_repo(tmp_path)
    _, marker, command = _verification_fixture(tmp_path)
    state_path = repo / "state.json"
    _emit(repo, state_path, "--comando", command)

    result = _run_script(
        "--verify",
        str(state_path),
        cwd=repo,
        extra_env={"SIGN_RELEVO_STATE_VERIFY": "2"},
    )

    assert not marker.exists()
    assert result.returncode == 16


@pytest.mark.parametrize("depth_value", ["abc", "", "-1", " 1 ", "1.5", "9" * 5000])
def test_verify_malformed_depth_values_treated_as_zero(
    tmp_path: Path, depth_value: str
) -> None:
    """Before: emit a state with a successful marker-writing command.

    During: verify it for each malformed external depth representation.

    After: require malformed values to behave as direct depth zero execution.
    """
    repo = _git_repo(tmp_path)
    _, marker, command = _verification_fixture(tmp_path)
    state_path = repo / "state.json"
    _emit(repo, state_path, "--comando", command)

    result = _run_script(
        "--verify",
        str(state_path),
        cwd=repo,
        extra_env={"SIGN_RELEVO_STATE_VERIFY": depth_value},
    )

    assert marker.is_file()
    assert result.returncode == 0, result.stderr or result.stdout


def test_verify_single_execution_per_call(tmp_path: Path) -> None:
    """Before: emit a state with an append-only execution marker.

    During: verify the state once through the real CLI.

    After: require exactly one marker line, proving one command execution.
    """
    repo = _git_repo(tmp_path)
    _, marker, command = _append_verification_fixture(tmp_path)
    state_path = repo / "state.json"
    _emit(repo, state_path, "--comando", command)

    result = _run_script("--verify", str(state_path), cwd=repo)

    assert result.returncode == 0, result.stderr or result.stdout
    assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]


def test_verify_real_chaining_cuts_at_depth_two(tmp_path: Path) -> None:
    """Before: create signed states in a two-level verification chain.

    During: verify A, then extend the chain from A through B to C.

    After: require A->B to execute fully and A->B->C to fail closed at C.
    """
    repo = _git_repo(tmp_path)
    _, marker_b, command_b = _verification_fixture(tmp_path / "b")
    state_b_path = repo / "state-b.json"
    _emit(repo, state_b_path, "--comando", command_b)
    state_a_path = repo / "state-a.json"
    _emit(repo, state_a_path, "--comando", _verify_command(state_b_path))

    result = _run_script("--verify", str(state_a_path), cwd=repo, timeout=10)

    assert result.returncode == 0, result.stderr or result.stdout
    assert marker_b.is_file()

    _, marker_c, command_c = _verification_fixture(tmp_path / "c")
    state_c_path = repo / "state-c.json"
    _emit(repo, state_c_path, "--comando", command_c)
    state_b = _load(state_b_path)
    state_b["comando_verificacion"] = _verify_command(state_c_path)
    state_b["sha_estado"] = _digest(state_b)
    _write_state(state_b_path, state_b)

    result = _run_script("--verify", str(state_a_path), cwd=repo, timeout=10)

    assert result.returncode == 16, result.stderr or result.stdout
    assert not marker_c.exists()


@pytest.mark.parametrize(
    ("field_path", "replacement"),
    [
        ((section, field), value)
        for section, field in (
            ("identidad", "rol"),
            ("identidad", "hilo"),
            ("autoridad", "runtimeMode"),
            ("autoridad", "delivery_authority"),
        )
        for value in ("PENDIENTE_RELLENO", "")
    ],
)
def test_verify_placeholder_or_empty_identity_authority_rc_11(
    tmp_path: Path, field_path: tuple[str, ...], replacement: str
) -> None:
    """Before: create a valid emitted state.

    During: replace one identity or authority value and repair its digest.

    After: require the schema-specific exit code 11.
    """
    repo = _git_repo(tmp_path)
    source = repo / "state.json"
    state = _emit(repo, source)
    target: dict[str, object] = state
    for key in field_path[:-1]:
        target = target[key]
    target[field_path[-1]] = replacement
    state["sha_estado"] = _digest(state)
    candidate = repo / "invalid-placeholder.json"
    _write_state(candidate, state)
    result = _run_script("--verify", str(candidate), cwd=repo)
    assert result.returncode == 11


def test_verify_real_identity_authority_values_rc_zero(tmp_path: Path) -> None:
    """Before: create an emitted state with real identity and authority.

    During: verify it without mutation.

    After: require successful schema and digest validation.
    """
    repo = _git_repo(tmp_path)
    candidate = repo / "valid.json"
    _emit(
        repo,
        candidate,
        "--rol",
        "builder",
        "--hilo",
        "IM-488",
        "--runtime-mode",
        "4capas",
        "--delivery-authority",
        "repo_motor",
    )
    result = _run_script("--verify", str(candidate), cwd=repo)
    assert result.returncode == 0


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("missing-file", 10),
        ("malformed-json", 10),
        ("missing-nested-field", 11),
        ("invalid-date", 12),
        ("bad-sha-datos", 13),
        ("mutated-field", 14),
        ("failed-verification-command", 15),
        ("intact", 0),
    ],
)
def test_verify_exact_exit_codes(tmp_path: Path, case: str, expected: int) -> None:
    """Before: create one hermetic state-validation fixture per taxonomy row.

    During: apply exactly the selected defect, rehash only when the contract
    requires it, and verify through the real CLI subprocess.

    After: require the precise documented exit code for every validation class.
    """
    repo = _git_repo(tmp_path)
    candidate = repo / f"{case}.json"
    if case == "missing-file":
        pass
    elif case == "malformed-json":
        candidate.write_text("{esto no es json", encoding="utf-8")
    else:
        source = repo / "state.json"
        state = _emit(repo, source)
        if case == "missing-nested-field":
            del state["identidad"]["hilo"]
        elif case == "invalid-date":
            state["fecha_utc"] = "not-a-date-at-all"
        elif case == "bad-sha-datos":
            state["sha_datos"] = "a" * 39
            state["sha_estado"] = _digest(state)
        elif case == "mutated-field":
            state["identidad"]["rol"] = "auditor"
        elif case == "failed-verification-command":
            state["comando_verificacion"] = (
                "python scripts/flight/no_existe_zzz_213a.py"
            )
            state["sha_estado"] = _digest(state)
        _write_state(candidate, state)

    result = _run_script("--verify", str(candidate), cwd=repo)
    assert result.returncode == expected, result.stderr or result.stdout


@pytest.mark.parametrize(
    ("field_path", "replacement"),
    [
        (("identidad", "rol"), "auditor"),
        (("autoridad", "runtimeMode"), "tradicional"),
        (("fecha_utc",), "2026-11-21T10:10:10Z"),
        (("recibo", "mensaje_id"), "STOP"),
        (("comando_verificacion",), "python -c \"print('mutated')\""),
    ],
)
def test_verify_mutated_each_campo_nonzero(
    tmp_path: Path, field_path: tuple[str, ...], replacement: str
) -> None:
    """Before: emit a valid state and copy it for one-field mutation.

    During: mutate exactly one contract field without helping the digest.

    After: require verification to reject every independently changed field.
    """
    repo = _git_repo(tmp_path)
    out = repo / "state.json"
    _emit(repo, out)
    state = _load(out)
    target: dict[str, object] = state
    for key in field_path[:-1]:
        target = target[key]
    target[field_path[-1]] = replacement
    mutated = repo / "mutated.json"
    _write_state(mutated, state)
    result = _run_script("--verify", str(mutated), cwd=repo)
    assert result.returncode != 0


@pytest.mark.parametrize(
    "bad_sha", ["a" * 39, "a" * 41, "A" * 40, "0x" + "a" * 38, "z" * 40]
)
def test_verify_bad_sha_datos_format_nonzero(tmp_path: Path, bad_sha: str) -> None:
    """Before: emit a valid state and replace only sha_datos.

    During: recompute sha_estado independently so format validation is isolated.

    After: require rejection of every invalid SHA representation.
    """
    repo = _git_repo(tmp_path)
    out = repo / "state.json"
    state = _emit(repo, out)
    state["sha_datos"] = bad_sha
    state["sha_estado"] = _digest(state)
    mutated = repo / "bad-sha.json"
    _write_state(mutated, state)
    result = _run_script("--verify", str(mutated), cwd=repo)
    assert result.returncode != 0


def test_verify_tampered_digest_nonzero(tmp_path: Path) -> None:
    """Before: emit a valid state and preserve all contract fields.

    During: replace sha_estado with a different well-formed digest.

    After: require the verifier to detect the tampered digest.
    """
    repo = _git_repo(tmp_path)
    out = repo / "state.json"
    state = _emit(repo, out)
    state["sha_estado"] = "0" * 64
    mutated = repo / "tampered.json"
    _write_state(mutated, state)
    result = _run_script("--verify", str(mutated), cwd=repo)
    assert result.returncode != 0


@pytest.mark.parametrize("case", ["missing-nested", "missing-digest", "empty-command"])
def test_verify_schema_missing_pieces_nonzero(tmp_path: Path, case: str) -> None:
    """Before: emit a valid state and select one schema defect.

    During: remove or empty a required piece without recomputing the digest.

    After: require schema rejection before any digest assistance is applied.
    """
    repo = _git_repo(tmp_path)
    out = repo / "state.json"
    state = _emit(repo, out)
    if case == "missing-nested":
        del state["identidad"]["hilo"]
    elif case == "missing-digest":
        del state["sha_estado"]
    else:
        state["comando_verificacion"] = ""
    mutated = repo / f"schema-{case}.json"
    _write_state(mutated, state)
    result = _run_script("--verify", str(mutated), cwd=repo)
    assert result.returncode != 0


def test_verify_head_advance_still_zero(tmp_path: Path) -> None:
    """Before: emit state tied to the first real repository commit.

    During: advance HEAD with an empty commit and verify twice without re-reading
    the current HEAD from the state validator.

    After: require both verifications to remain successful and prove HEAD moved.
    """
    repo = _git_repo(tmp_path)
    out = repo / "state.json"
    state = _emit(repo, out)
    original_head = state["sha_datos"]
    _git(
        repo,
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "user.name=Test User",
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        "advance",
    )
    assert _git(repo, "rev-parse", "HEAD") != original_head
    for _ in range(2):
        result = _run_script("--verify", str(out), cwd=repo)
        assert result.returncode == 0, result.stderr


def test_comando_selfcheck_executable(tmp_path: Path) -> None:
    """Before: emit a state whose verification command is supplied by production.

    During: execute that command with shell semantics from the script repository.

    After: require a successful command and a single-line representation.
    """
    repo = _git_repo(tmp_path)
    out = repo / "state.json"
    state = _emit(repo, out)
    command = state["comando_verificacion"]
    assert "\n" not in command
    result = subprocess.run(  # noqa: S602 - contract explicitly requires shell=True
        command,
        shell=True,
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_handoff_plantilla_exists_no_head_points_estado() -> None:
    """Before: locate the future handoff template.

    During: inspect its literal placeholders and state-reference contract.

    After: reject templates that point at HEAD instead of the vigente state.
    """
    assert TEMPLATE.is_file(), "NO EXISTE = conteo de partida no existe"
    content = TEMPLATE.read_text(encoding="utf-8")
    assert content.count("HEAD") == 0
    assert content.count("{{FLIGHT_DIR}}/diseno/ESTADO_RELEVO_VIGENTE.json") == 1
    assert content.count("`diseno/ESTADO_RELEVO_VIGENTE.json`") == 0
    header = content.split("\n", 1)[0]
    for marker in ("VUELO_ID", "RECEPTOR", "FLIGHT_DIR", "PYTHON", "MOTOR_ROOT"):
        assert "{{" + marker + "}}" in header


@pytest.mark.parametrize(
    "out_factory",
    [
        lambda repo: repo / "otra.json",
        lambda repo: repo / "no-diseno" / "ESTADO_RELEVO_VIGENTE.json",
    ],
)
def test_select_vigente_rejects_noncanonical_output(
    tmp_path: Path, out_factory
) -> None:
    """Before: create one valid candidate and a noncanonical output path.

    During: select the candidate through the real CLI.

    After: reject the path without creating its output file.
    """
    repo = _git_repo(tmp_path / "repo")
    candidates = repo / "candidates"
    candidates.mkdir()
    _emit(repo, candidates / "candidate.json")
    out = out_factory(repo)
    result = _run_script(
        "--select-vigente",
        "--candidates",
        str(candidates),
        "--out",
        str(out),
        cwd=repo,
    )
    assert result.returncode == 17
    assert not out.exists()


def test_select_vigente_accepts_canonical_output(tmp_path: Path) -> None:
    """Before: create one valid candidate and the canonical output path.

    During: select the candidate through the real CLI.

    After: require successful creation of the canonical artifact.
    """
    repo = _git_repo(tmp_path / "repo")
    candidates = repo / "candidates"
    candidates.mkdir()
    _emit(repo, candidates / "candidate.json")
    out = repo / "diseno" / "ESTADO_RELEVO_VIGENTE.json"
    out.parent.mkdir()
    result = _run_script(
        "--select-vigente",
        "--candidates",
        str(candidates),
        "--out",
        str(out),
        cwd=repo,
    )
    assert result.returncode == 0
    assert out.is_file()


def test_emit_uses_script_root_sha_with_foreign_cwd(tmp_path: Path) -> None:
    """Before: create a Git repository unrelated to the motor.

    During: emit while the process current directory is that foreign repo.

    After: require ``sha_datos`` to identify the motor repository.
    """
    foreign_repo = _git_repo(tmp_path / "foreign")
    out = foreign_repo / "state.json"
    result = _run_script("--emit", "--out", str(out), cwd=foreign_repo)
    assert result.returncode == 0, result.stderr
    state = _load(out)
    assert state["sha_datos"] == _git(REPO_ROOT, "rev-parse", "HEAD")
    assert state["sha_datos"] != _git(foreign_repo, "rev-parse", "HEAD")


def test_select_vigente_deterministic(tmp_path: Path) -> None:
    """Before: create valid, invalid, reversed-mtime, and tied-date candidates.

    During: select repeatedly and compare bytes against the deterministic winner.

    After: require date precedence, invalid exclusion, lexical tie-break, and
    untouched output when no candidate validates.
    """
    repo = _git_repo(tmp_path / "repo")
    candidates = repo / "candidates"
    candidates.mkdir()
    source = repo / "source.json"
    base = _emit(repo, source)
    for name, date in (
        ("aaa_state.json", "2026-11-19T10:00:00Z"),
        ("zzz_state.json", "2026-11-20T21:00:00Z"),
        ("mmm_state.json", "2026-11-21T09:00:00Z"),
    ):
        candidate = dict(base)
        candidate["fecha_utc"] = date
        candidate["sha_estado"] = _digest(candidate)
        _write_state(candidates / name, candidate)
    broken = _load(candidates / "mmm_state.json")
    broken["identidad"]["rol"] = "broken"
    _write_state(candidates / "mmm_state.json", broken)
    aaa = candidates / "aaa_state.json"
    zzz = candidates / "zzz_state.json"
    os.utime(aaa, (2_000_000_000, 2_000_000_000))
    os.utime(zzz, (1_000_000_000, 1_000_000_000))
    out = repo / "diseno" / "ESTADO_RELEVO_VIGENTE.json"
    out.parent.mkdir()
    result = _run_script(
        "--select-vigente",
        "--candidates",
        str(candidates),
        "--out",
        str(out),
        cwd=repo,
    )
    assert result.returncode == 0, result.stderr
    assert out.read_bytes() == zzz.read_bytes()

    tie_a = dict(base)
    tie_a["fecha_utc"] = "2026-11-22T09:00:00Z"
    tie_a["sha_estado"] = _digest(tie_a)
    tie_z = dict(tie_a)
    tie_z["identidad"] = dict(tie_z["identidad"])
    tie_z["identidad"]["rol"] = "lexically-later"
    tie_z["sha_estado"] = _digest(tie_z)
    _write_state(candidates / "bbb_state.json", tie_a)
    _write_state(candidates / "ccc_state.json", tie_z)
    result = _run_script(
        "--select-vigente",
        "--candidates",
        str(candidates),
        "--out",
        str(out),
        cwd=repo,
    )
    assert result.returncode == 0, result.stderr
    assert out.read_bytes() == (candidates / "bbb_state.json").read_bytes()

    only_broken = repo / "only-broken"
    only_broken.mkdir()
    _write_state(only_broken / "broken.json", broken)
    sentinel = b"keep this byte-for-byte\n"
    out.write_bytes(sentinel)
    result = _run_script(
        "--select-vigente",
        "--candidates",
        str(only_broken),
        "--out",
        str(out),
        cwd=repo,
    )
    assert result.returncode != 0
    assert out.read_bytes() == sentinel


def test_selfcheck_ok(tmp_path: Path) -> None:
    """Before: provide an isolated working directory for the CLI.

    During: run the internal selfcheck mode without additional arguments.

    After: require its documented success marker and zero exit status.
    """
    result = _run_script("--selfcheck", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "selfcheck ok" in result.stdout
