"""Tests WOT-2026-040z: autoridad de sesion cableada en el push."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import check_push_authority as cpa


def _declare(root: Path, tipo: str) -> Path:
    session_dir = root / ".agent" / "runtime" / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / "session_type.json"
    path.write_text(
        json.dumps({"tipo": tipo, "declared_at": "2026-10-25T00:00:00+00:00"}),
        encoding="utf-8",
    )
    return path


MAIN_REFS = ["refs/heads/main"]
BRANCH_REFS = ["refs/heads/feature-x"]


def _build_single_script_rig(tmp_path: Path) -> tuple[Path, Path, dict[str, str], str]:
    """Monta un repo real con solo el script de autoridad disponible."""
    repo_root = Path(__file__).resolve().parents[2]
    bare = tmp_path / "bare.git"
    work = tmp_path / "work"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "PRE_COMMIT", "DESIGN_PUSH"))
    }
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main", str(bare)],
        env=env,
        check=True,
    )
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, env=env, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.invalid"],
        cwd=work,
        env=env,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "t"], cwd=work, env=env, check=True)
    scripts_dir = work / "scripts"
    scripts_dir.mkdir()
    script = scripts_dir / "check_push_authority.py"
    shutil.copyfile(repo_root / "scripts" / "check_push_authority.py", script)
    (work / "initial.txt").write_text("initial\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "initial.txt"], cwd=work, env=env, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "initial"], cwd=work, env=env, check=True
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return work, script, env, sha


def test_script_copied_alone_without_flight_imports_fine(tmp_path: Path) -> None:
    work, script, env, sha = _build_single_script_rig(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(script), "--native", "origin", "unused"],
        cwd=work,
        env=env,
        input=f"refs/heads/feature-x {sha} refs/heads/feature-x {'0' * 40}\n",
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0
    assert "FileNotFoundError" not in output
    assert "ModuleNotFoundError" not in output
    assert "check_pipeline_close_receipt.py" not in output


def test_test_branch_gate_without_suite_seal_blocks(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[str] = []

    class FakeAuthorization:
        @staticmethod
        def is_motor_push(_root):
            return True

        @staticmethod
        def verify_suite_seal(_root, _sha):
            calls.append("suite")
            return False, "suite-seal-missing"

        @staticmethod
        def ticket_window_gitleaks_gate(*_args, **_kwargs):
            calls.append("gitleaks")
            raise AssertionError("gitleaks must follow a valid suite seal")

    monkeypatch.setattr(cpa, "_load_authorization_module", lambda: FakeAuthorization)
    reason = cpa._check_test_branch_gate(
        tmp_path,
        [_line("refs/heads/ci/prueba-vuelo-20261026b", "a" * 40)],
        {},
    )
    assert reason == "suite-seal-missing"
    assert calls == ["suite"]


def test_test_branch_gate_gitleaks_failure_blocks_after_suite(
    tmp_path: Path, monkeypatch
):
    class FakeAuthorization:
        @staticmethod
        def is_motor_push(_root):
            return True

        @staticmethod
        def verify_suite_seal(_root, _sha):
            return True, None

        @staticmethod
        def ticket_window_gitleaks_gate(_root, range_spec):
            assert range_spec == "b" * 40 + ".." + "a" * 40
            return SimpleNamespace(allowed=False, reason="gitleaks-findings")

    monkeypatch.setattr(cpa, "_load_authorization_module", lambda: FakeAuthorization)
    reason = cpa._check_test_branch_gate(
        tmp_path,
        [
            {
                **_line("refs/heads/ci/prueba-vuelo-20261026b", "a" * 40),
                "remote_sha": "b" * 40,
            }
        ],
        {},
    )
    assert reason == "gitleaks-findings"


def test_test_branch_gate_clean_and_non_motor_paths_pass(tmp_path: Path, monkeypatch):
    calls: list[str] = []

    class FakeAuthorization:
        @staticmethod
        def is_motor_push(_root):
            calls.append("motor")
            return True

        @staticmethod
        def verify_suite_seal(_root, _sha):
            calls.append("suite")
            return True, None

        @staticmethod
        def ticket_window_gitleaks_gate(_root, range_spec):
            calls.append(range_spec)
            return SimpleNamespace(allowed=True, reason="gitleaks-clean")

    monkeypatch.setattr(cpa, "_load_authorization_module", lambda: FakeAuthorization)
    assert (
        cpa._check_test_branch_gate(
            tmp_path,
            [_line("refs/heads/ci/prueba-vuelo-20261026b", "a" * 40)],
            {},
        )
        is None
    )
    assert calls == ["motor", "suite", "a" * 40]

    class DestinationAuthorization(FakeAuthorization):
        @staticmethod
        def is_motor_push(_root):
            return False

    monkeypatch.setattr(
        cpa, "_load_authorization_module", lambda: DestinationAuthorization
    )
    assert (
        cpa._check_test_branch_gate(
            tmp_path,
            [_line("refs/heads/ci/prueba-vuelo-20261026b", "a" * 40)],
            {},
        )
        is None
    )


def test_test_branch_gate_ignores_main_and_feature_refs(
    tmp_path: Path, monkeypatch
) -> None:
    """m-04: main y una rama feature no activan el gate nuevo (ni siquiera
    carga el verificador): la excepcion toca solo refs/heads/ci/prueba-*."""

    def _boom():
        raise AssertionError(
            "el gate de rama de prueba no debe cargar el verificador para "
            "refs que no empiecen por refs/heads/ci/prueba-"
        )

    monkeypatch.setattr(cpa, "_load_authorization_module", _boom)
    lines = [
        _line("refs/heads/main", "a" * 40),
        _line("refs/heads/feature-x", "b" * 40),
    ]
    assert cpa._check_test_branch_gate(tmp_path, lines, {}) is None


def test_test_branch_gate_realistic_fresh_seal_and_clean_gitleaks(
    tmp_path: Path, monkeypatch
) -> None:
    from scripts.flight import verify_user_authorization as vua

    sha = "a" * 40
    started_at = "2026-12-09T00:00:00.000Z"
    finished_at = "2026-12-09T00:30:00.000Z"
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    seal = {
        "status": "finished",
        "exit_code": 0,
        "tested_commit_sha": sha,
        "level": "all",
        "args_mode": "default_discovery",
        "stamp_scope": "revalidated_at_window_close",
        "stamp_tree_dirty": False,
        "started_at": started_at,
        "finished_at": finished_at,
    }
    (runtime / "last-run.json").write_text(json.dumps(seal), encoding="utf-8")
    (runtime / "run_history.jsonl").write_text(
        json.dumps(
            {
                "tested_commit_sha": sha,
                "started_at": started_at,
                "finished_at": finished_at,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        vua,
        "assert_canonical_suite_green",
        lambda *_: (True, {"reason": "fresh_green"}),
    )
    monkeypatch.setattr(vua, "is_motor_push", lambda _root: True)
    monkeypatch.setattr(
        vua,
        "ticket_window_gitleaks_gate",
        lambda _root, _range: vua.Decision(True, "gitleaks-clean"),
    )
    monkeypatch.setattr(cpa, "_load_authorization_module", lambda: vua)
    assert (
        cpa._check_test_branch_gate(
            tmp_path,
            [_line("refs/heads/ci/prueba-vuelo-20261026b", sha)],
            {},
        )
        is None
    )


def test_native_test_branch_without_verifier_module_blocks(tmp_path: Path) -> None:
    """E2E real via --native (fail-closed): el rig solo copia este script, sin
    scripts/flight/, asi que el motivo real es 'verificador no disponible', NO
    'suite-seal-missing' (ese camino unitario ya lo cubre
    test_test_branch_gate_without_suite_seal_blocks). Precision del motivo
    senalada en revision P34 (MiMo BA257, nonce 9d4f46d9d16bb58a48e1bd7512d3656c):
    el nombre y la asercion anteriores solo comprobaban rc != 0, lo que pasaria
    igual para cualquier motivo de bloqueo."""
    work, script, env, sha = _build_single_script_rig(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(script), "--native", "origin", "unused"],
        cwd=work,
        env=env,
        input=(
            f"refs/heads/ci/prueba-vuelo-20261026b {sha} "
            f"refs/heads/ci/prueba-vuelo-20261026b {'0' * 40}\n"
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert "rama de prueba sin preflight" in output
    assert "verificador no disponible" in output
    assert "rama de prueba sin preflight" in proc.stderr


def test_receipt_verifier_missing_module_warns_but_passes_in_warn_mode(
    tmp_path: Path,
) -> None:
    work, script, env, sha = _build_single_script_rig(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(script), "--native", "origin", "unused"],
        cwd=work,
        env=env,
        input=f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n",
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    # Mutante: restaurar el override eliminado haria fallar este contrato (rc 1).
    assert proc.returncode == 0
    assert "verificador no disponible" in output
    assert "check_pipeline_close_receipt.py" in output


def test_receipt_verifier_missing_module_blocks_in_enforce_mode(tmp_path: Path) -> None:
    work, script, env, sha = _build_single_script_rig(tmp_path)
    enforce_env = {**env, "PIPELINE_CLOSE_RECEIPT_ENFORCE": "1"}
    proc = subprocess.run(
        [sys.executable, str(script), "--native", "origin", "unused"],
        cwd=work,
        env=enforce_env,
        input=f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n",
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 1
    assert "verificador no disponible" in output


def test_run_diseno_authority_remains_independent_of_missing_receipt_verifier(
    tmp_path: Path,
) -> None:
    work, script, env, sha = _build_single_script_rig(tmp_path)
    _declare(work, "diseno")
    cpa.write_manifest(work / ".git", "origin", "unused", [_line(MAIN_REFS[0], sha)], 1)
    run_env = {
        **env,
        "PRE_COMMIT_REMOTE_NAME": "origin",
        "PRE_COMMIT_REMOTE_URL": "unused",
        "PRE_COMMIT_REMOTE_BRANCH": "refs/heads/main",
        "PRE_COMMIT_TO_REF": sha,
    }
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=work,
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert "FAIL: sesion declarada 'diseno'" in output
    assert "verificador no disponible" in output


def test_run_legacy_warns_but_passes_with_missing_receipt_verifier(
    tmp_path: Path,
) -> None:
    work, script, env, sha = _build_single_script_rig(tmp_path)
    run_env = {
        **env,
        "PRE_COMMIT_REMOTE_BRANCH": "refs/heads/main",
        "PRE_COMMIT_TO_REF": sha,
    }
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=work,
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0
    assert "verificador no disponible" in output


def test_040z_diseno_push_a_main_bloquea(tmp_path: Path) -> None:
    """Mutation DoD: declarada diseno + push a main -> rc != 0 con
    instrucciones exactas de redeclaracion."""
    _declare(tmp_path, "diseno")
    rc = cpa.run(tmp_path, stdin_remote_refs=MAIN_REFS, env={})
    assert rc == 1


def test_040z_desarrollo_push_a_main_pasa(tmp_path: Path) -> None:
    _declare(tmp_path, "desarrollo")
    rc = cpa.run(tmp_path, stdin_remote_refs=MAIN_REFS, env={})
    assert rc == 0


def test_040z_sin_declaracion_es_warn_no_bloquea(tmp_path: Path) -> None:
    """Decision (b): sesiones legacy sin declaracion -> WARN rc 0."""
    rc = cpa.run(tmp_path, stdin_remote_refs=MAIN_REFS, env={})
    assert rc == 0


def test_040z_diseno_push_a_otra_rama_pasa(tmp_path: Path) -> None:
    _declare(tmp_path, "diseno")
    rc = cpa.run(tmp_path, stdin_remote_refs=BRANCH_REFS, env={})
    assert rc == 0


def test_040z_escape_design_push_reason_deja_rastro(tmp_path: Path) -> None:
    """Decision (a): escape = DESIGN_PUSH_REASON no vacio, registrado en el
    log auditable; motivo vacio NO escapa."""
    _declare(tmp_path, "diseno")
    log_path = tmp_path / ".agent" / "runtime" / "session" / "design_push_log.jsonl"

    rc = cpa.run(
        tmp_path, stdin_remote_refs=MAIN_REFS, env={"DESIGN_PUSH_REASON": "  "}
    )
    assert rc == 1  # motivo vacio: no escapa

    rc = cpa.run(
        tmp_path,
        stdin_remote_refs=MAIN_REFS,
        env={"DESIGN_PUSH_REASON": "hotfix coordinado con la orquestadora"},
    )
    assert rc == 0
    entries = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()
    ]
    assert entries[-1]["reason"] == "hotfix coordinado con la orquestadora"
    assert entries[-1]["mechanism"] == "DESIGN_PUSH_REASON"


def test_040z_fallback_premote_branch(tmp_path: Path) -> None:
    """152k (sustituye el fallback por entorno de 040z-r1).

    Antes: sin stdin, PRE_COMMIT_REMOTE_BRANCH=main -> rc 1 y =feature-x -> rc 0.
    Ahora: ese entorno describe UNA sola ref (la primera con remote existente) y
    NO es fuente de verdad: sin manifiesto del hook nativo las refs son
    desconocidas y diseno falla CERRADO tanto con main como con feature-x (el
    rc 0 de feature-x era justo el blocker multi-ref). Las demas sesiones no
    cambian.
    """
    _declare(tmp_path, "diseno")
    for branch in ("main", "feature-x"):
        rc = cpa.run(
            tmp_path,
            stdin_remote_refs=None,
            env={"PRE_COMMIT_REMOTE_BRANCH": branch},
        )
        assert rc == 1
    _declare(tmp_path, "desarrollo")
    rc = cpa.run(
        tmp_path, stdin_remote_refs=None, env={"PRE_COMMIT_REMOTE_BRANCH": "main"}
    )
    assert rc == 0


def _manifest_env(common: Path, lines: list[dict[str, str]]) -> dict[str, str]:
    cpa.write_manifest(common, "origin", "u", lines, 0)
    return {
        "PRE_COMMIT_REMOTE_NAME": "origin",
        "PRE_COMMIT_REMOTE_URL": "u",
        "PRE_COMMIT_TO_REF": lines[0]["local_sha"],
    }


def _line(remote_ref: str, sha: str) -> dict[str, str]:
    return {
        "local_ref": remote_ref,
        "local_sha": sha,
        "remote_ref": remote_ref,
        "remote_sha": "0" * 40,
    }


@pytest.mark.parametrize(
    ("verification", "expected"),
    [
        (SimpleNamespace(ok=True, reason="recibo valido"), None),
        (
            SimpleNamespace(ok=False, reason="S: SHA de otro motor"),
            "S: SHA de otro motor",
        ),
        (
            SimpleNamespace(ok=False, reason="declaration L2: expirada"),
            "declaration L2: expirada",
        ),
    ],
)
def test_040z_main_receipt_verification_covers_s_and_l2_failures(
    tmp_path: Path, monkeypatch, verification, expected
) -> None:
    """The main-ref gate must propagate receipt failures, including S/L2.

    The three outcomes model a valid receipt, a receipt whose S evidence was
    produced by another motor, and a missing/expired L2 declaration.  A mutant
    that ignores ``verify`` and always returns ``None`` fails both negative
    cases.
    """
    calls = []

    def fake_verify(repo, sha, motor_root, *, ensayo):
        calls.append((repo, sha, motor_root, ensayo))
        return verification

    monkeypatch.setattr(cpa.check_pipeline_close_receipt, "verify", fake_verify)

    sha = "a" * 40
    assert cpa._check_main_receipt(tmp_path, [_line(MAIN_REFS[0], sha)], {}) == expected
    assert calls == [(tmp_path, sha, tmp_path, False)]


def test_040z_manifest_equivalente_del_fallback(tmp_path: Path) -> None:
    """152k: la asercion equivalente del fallback, ahora sobre el MANIFIESTO.

    El manifiesto trae TODAS las refs: una rama + main bloquea (lo que el
    fallback por entorno no veia); solo ramas pasa.
    """
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    common = tmp_path / ".git"
    _declare(tmp_path, "diseno")
    env = _manifest_env(
        common, [_line("refs/heads/feature-x", "a" * 40), _line(MAIN_REFS[0], "b" * 40)]
    )
    assert cpa.run(tmp_path, stdin_remote_refs=None, env=env) == 1
    env = _manifest_env(common, [_line("refs/heads/feature-x", "c" * 40)])
    assert cpa.run(tmp_path, stdin_remote_refs=None, env=env) == 0


def test_040z_hook_wired_in_pre_commit_pre_push() -> None:
    """DoD minimo de la orquestadora: el hook esta en .pre-commit-config.yaml
    con stages: [pre-push], always_run y pass_filenames false."""
    config = (
        Path(__file__).resolve().parent.parent.parent / ".pre-commit-config.yaml"
    ).read_text(encoding="utf-8")
    assert "check-push-authority" in config
    assert "check_push_authority.py" in config
    entry_idx = config.index("- id: check-push-authority")
    block = config[entry_idx : entry_idx + 400]
    assert "stages: [pre-push]" in block
    assert "always_run: true" in block
    assert "pass_filenames: false" in block


def test_040z_bootstrap_declaration_writes_session_type(tmp_path: Path) -> None:
    """Decision (b): --session-type explicito escribe session_type.json con
    rastro; sin el flag no se escribe nada (nunca se adivina)."""
    from scripts import destination_context as dc

    dest = tmp_path / "dest"
    (dest / ".agent" / "config").mkdir(parents=True)
    (dest / ".agent" / "config" / "motor_destination_link.json").write_text(
        "{}", encoding="utf-8"
    )
    # Sin --session-type: no hay fichero.
    rc = dc.main(["--bootstrap", "--project-root", str(dest)])
    assert rc == 0
    assert not (dest / ".agent" / "runtime" / "session" / "session_type.json").exists()
    # Con --session-type: fichero con rastro.
    rc = dc.main(
        ["--bootstrap", "--project-root", str(dest), "--session-type", "desarrollo"]
    )
    assert rc == 0
    data = json.loads(
        (dest / ".agent" / "runtime" / "session" / "session_type.json").read_text(
            encoding="utf-8"
        )
    )
    assert data["tipo"] == "desarrollo"
    assert "declared_at" in data and "declared_by" in data
    # Valor invalido: rechazado.
    rc = dc.main(
        ["--bootstrap", "--project-root", str(dest), "--session-type", "improvisado"]
    )
    assert rc == 1


def test_040z_r2_feature_main_y_tags_main_no_son_main(tmp_path: Path) -> None:
    """Ronda 2 (hallazgo Codex): endswith('/main') era falso positivo;
    igualdad exacta con refs/heads/main."""
    # 152k ronda 3: con 'desarrollo' evaluate() devolvia 0 antes de mirar las
    # refs y el test no discriminaba _is_main_target; 'diseno' si lo ejerce.
    _declare(tmp_path, "diseno")
    assert (
        cpa.run(
            tmp_path,
            stdin_remote_refs=["refs/heads/feature/main", "refs/tags/main"],
            env={},
        )
        == 0
    )
    assert cpa.run(tmp_path, stdin_remote_refs=["refs/heads/main"], env={}) == 1


def test_040z_r2_fallback_stale_no_aplica_con_refs_en_stdin(
    tmp_path: Path,
) -> None:
    """Ronda 2 (hallazgo Codex): si el stdin trae refs, PRE_COMMIT_REMOTE_BRANCH
    stale no bloquea un push real a feature-x."""
    _declare(tmp_path, "diseno")
    rc = cpa.run(
        tmp_path,
        stdin_remote_refs=["refs/heads/feature-x"],
        env={"PRE_COMMIT_REMOTE_BRANCH": "main"},
    )
    assert rc == 0


def test_040z_r2_tipo_desconocido_o_ausente_bloquea(tmp_path: Path) -> None:
    """Ronda 2 (hallazgo Codex): declaracion con tipo desconocido o ausente no
    es autoridad (fail-closed): pide redeclarar."""
    session_dir = tmp_path / ".agent" / "runtime" / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / "session_type.json"
    path.write_text(json.dumps({"tipo": "improvisado"}), encoding="utf-8")
    assert cpa.run(tmp_path, stdin_remote_refs=MAIN_REFS, env={}) == 1
    path.write_text(json.dumps({"declared_at": "t"}), encoding="utf-8")
    assert cpa.run(tmp_path, stdin_remote_refs=MAIN_REFS, env={}) == 1
