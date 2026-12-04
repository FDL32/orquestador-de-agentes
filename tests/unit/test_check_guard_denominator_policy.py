from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from scripts.prefix_resolver import _git_env_without_repo_identity


ROOT = Path(__file__).resolve().parents[2]
META = ROOT / "scripts" / "check_guard_denominator_policy.py"


def _repo(tmp_path: Path, *, include_meta: bool = True) -> tuple[Path, Path]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(
        ROOT / "scripts" / "prefix_resolver.py",
        scripts / "prefix_resolver.py",
    )
    if include_meta:
        shutil.copy2(META, scripts / META.name)
    (scripts / "check_synthetic.py").write_text(
        "import sys\nprint(sys.argv[1] if len(sys.argv) > 1 else 'OK')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    policy = {
        "version": 1,
        "guards": {
            "scripts/check_synthetic.py": {
                "clase": "no_denominator",
                "skip_explicito": "no",
            },
        },
    }
    if include_meta:
        policy["guards"]["scripts/check_guard_denominator_policy.py"] = {
            "clase": "no_denominator",
            "skip_explicito": "no",
        }
    path = scripts / "guard_denominator_policy.yaml"
    path.write_text(yaml.safe_dump(policy, sort_keys=False), encoding="utf-8")
    subprocess.run(["git", "add", "scripts"], cwd=tmp_path, check=True)
    return tmp_path, path


def _run(repo: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(repo / "scripts" / META.name),
            "--motor-root",
            str(repo),
            *extra,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_entry_present_prints_denominator(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert "N check_*.py auditados=2" in result.stdout
    assert "M entradas=2" in result.stdout


def test_guard_without_entry_names_guard(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    data = _load(policy)
    del data["guards"]["scripts/check_synthetic.py"]
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    result = _run(repo)
    assert result.returncode == 1
    assert "scripts/check_synthetic.py" in result.stderr


def test_probe_with_marker_passes(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    data = _load(policy)
    data["guards"]["scripts/check_synthetic.py"]["probe"] = {
        "comando": ["{python}", "{root}/scripts/check_synthetic.py", "MARKER"],
        "cwd": "{tmpdir}",
        "preparacion": [],
        "marcador": "MARKER",
        "flujo": "stdout",
        "timeout_s": 5,
    }
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert "P probes ejecutados=1" in result.stdout


def test_probe_without_marker_fails(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    data = _load(policy)
    data["guards"]["scripts/check_synthetic.py"]["probe"] = {
        "comando": ["{python}", "{root}/scripts/check_synthetic.py", "OK"],
        "cwd": "{tmpdir}",
        "preparacion": [],
        "marcador": "MISSING",
        "flujo": "stdout",
        "timeout_s": 5,
    }
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert _run(repo).returncode == 1


def test_probe_marker_in_wrong_flow_fails(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    encoding = repo / "scripts" / "check_encoding_guard.py"
    shutil.copy2(ROOT / "scripts" / "check_encoding_guard.py", encoding)
    subprocess.run(["git", "add", str(encoding)], cwd=repo, check=True)
    data = _load(policy)
    data["guards"]["scripts/check_synthetic.py"]["probe"] = {
        "comando": ["{python}", "{root}/scripts/check_encoding_guard.py"],
        "cwd": "{tmpdir}",
        "preparacion": ["git-init"],
        "marcador": "SKIP EXPLICITO",
        "flujo": "stdout",
        "timeout_s": 10,
    }
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert _run(repo).returncode == 1


def test_malicious_command_is_rejected_without_execution(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    data = _load(policy)
    data["guards"]["scripts/check_synthetic.py"]["probe"] = {
        "comando": ["cmd.exe", "{root}/scripts/check_synthetic.py"],
        "cwd": "{tmpdir}",
        "preparacion": [],
        "marcador": "OK",
        "flujo": "stdout",
        "timeout_s": 5,
    }
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    result = _run(repo)
    assert result.returncode == 1
    assert "must be exactly {python}" in result.stderr


def test_probe_outside_scripts_is_rejected(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("print('OK')\n", encoding="utf-8")
    data = _load(policy)
    data["guards"]["scripts/check_synthetic.py"]["probe"] = {
        "comando": ["{python}", "{root}/outside.py"],
        "cwd": "{tmpdir}",
        "preparacion": [],
        "marcador": "OK",
        "flujo": "stdout",
        "timeout_s": 5,
    }
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert _run(repo).returncode == 1


def test_self_entry_is_required(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    data = _load(policy)
    del data["guards"]["scripts/check_guard_denominator_policy.py"]
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    result = _run(repo)
    assert result.returncode == 1
    assert "check_guard_denominator_policy.py" in result.stderr


def test_empty_universe_is_explicit_skip(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path, include_meta=False)
    (repo / "scripts" / "check_synthetic.py").unlink()
    shutil.copy2(META, repo / "scripts" / META.name)
    policy.write_text("version: 1\nguards: {}\n", encoding="utf-8")
    subprocess.run(
        ["git", "rm", "--cached", "-q", "scripts/check_synthetic.py"],
        cwd=repo,
        check=True,
    )
    result = _run(repo)
    assert result.returncode == 0
    assert "SKIP EXPLICITO" in result.stdout and "No es un PASS" in result.stdout


def test_empty_policy_with_universe_fails(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    policy.write_text("version: 1\nguards: {}\n", encoding="utf-8")
    result = _run(repo)
    assert result.returncode == 1
    assert "check_synthetic.py" in result.stderr


def test_unreadable_or_invalid_class_fails(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    policy.write_text(
        "version: 1\nguards:\n  scripts/check_synthetic.py:\n    clase: invented\n    skip_explicito: no\n",
        encoding="utf-8",
    )
    assert _run(repo).returncode == 1
    policy.write_text("not: [valid", encoding="utf-8")
    assert _run(repo).returncode == 1


def test_invalid_skip_value_names_guard(tmp_path: Path) -> None:
    repo, policy = _repo(tmp_path)
    data = _load(policy)
    data["guards"]["scripts/check_synthetic.py"]["skip_explicito"] = "quizas"
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    result = _run(repo)
    assert result.returncode == 1
    assert "scripts/check_synthetic.py" in result.stderr


def test_declared_guard_without_pre_commit_is_not_false_positive(
    tmp_path: Path,
) -> None:
    repo, _ = _repo(tmp_path)
    assert not (repo / ".pre-commit-config.yaml").exists()
    assert _run(repo).returncode == 0
    policy = repo / "scripts" / "guard_denominator_policy.yaml"
    data = _load(policy)
    del data["guards"]["scripts/check_synthetic.py"]
    policy.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert _run(repo).returncode == 1


def test_probe_sanitizes_linked_worktree_and_preserves_partial_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c-03: a linked-worktree probe is hermetic and the unsanitized mutant is red.

    Before: a temporary linked worktree supplies ``GIT_DIR`` and
        ``GIT_INDEX_FILE`` to a probe that initializes another temporary repo.
    During: compares complete config output, runs a partial commit, audits the
        probe through the production entry point, then runs the no-``env`` mutant.
    After: the production probe sees ``bare=="false"`` and its own
        ``--absolute-git-dir``, the partial commit contains only the staged
        file, config is unchanged, and the unsanitized mutant's
        ``--absolute-git-dir`` resolves to the primary repo (no ``mutant/.git``
        is ever created); on Windows the mutant additionally reports
        ``core.bare=true`` as a platform-specific side effect, never accepted
        as the universal criterion.
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    scripts = primary / "scripts"
    scripts.mkdir()
    shutil.copy2(META, scripts / META.name)
    shutil.copy2(
        ROOT / "scripts" / "prefix_resolver.py", scripts / "prefix_resolver.py"
    )
    (scripts / "check_synthetic.py").write_text("print('OK')\n", encoding="utf-8")
    probe = scripts / "probe.py"
    probe.write_text(
        "import subprocess\n"
        "from pathlib import Path\n"
        "bare = subprocess.run(['git', 'config', '--get', 'core.bare'], "
        "capture_output=True, text=True, check=True).stdout.strip()\n"
        "abs_git_dir = subprocess.run(['git', 'rev-parse', '--absolute-git-dir'], "
        "capture_output=True, text=True, check=True).stdout.strip()\n"
        "assert bare == 'false'\n"
        "assert Path(abs_git_dir).resolve() == (Path.cwd() / '.git').resolve()\n"
        "print(f'[probe-own-repo] bare={bare} abs_git_dir={abs_git_dir}')\n",
        encoding="utf-8",
    )
    policy = scripts / "guard_denominator_policy.yaml"
    policy.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "guards": {
                    "scripts/check_synthetic.py": {
                        "clase": "no_denominator",
                        "skip_explicito": "no",
                        "probe": {
                            "comando": ["{python}", "{root}/scripts/probe.py"],
                            "cwd": "{tmpdir}",
                            "preparacion": ["git-init"],
                            "marcador": "[probe-own-repo]",
                            "flujo": "stdout",
                            "timeout_s": 10,
                        },
                    },
                    "scripts/check_guard_denominator_policy.py": {
                        "clase": "no_denominator",
                        "skip_explicito": "no",
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=primary, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=primary, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=primary,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=primary, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=primary, check=True)

    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "linked", str(linked)],
        cwd=primary,
        check=True,
    )
    clean_env = _git_env_without_repo_identity()
    index_path = Path(
        subprocess.run(
            ["git", "rev-parse", "--git-path", "index"],
            cwd=linked,
            env=clean_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    ).resolve()

    (linked / "alpha.txt").write_text("alpha\n", encoding="utf-8")
    (linked / "beta.txt").write_text("beta\n", encoding="utf-8")
    subprocess.run(["git", "add", "alpha.txt"], cwd=linked, env=clean_env, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "partial",
        ],
        cwd=linked,
        env=clean_env,
        check=True,
    )
    committed = subprocess.run(
        ["git", "show", "--format=", "--name-only", "HEAD"],
        cwd=linked,
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert committed == ["alpha.txt"]
    assert (linked / "beta.txt").is_file()

    before_config = subprocess.run(
        ["git", "config", "--list"],
        cwd=primary,
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    monkeypatch.setenv("GIT_DIR", str(primary / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(index_path))
    monkeypatch.setenv("GIT_PREFIX", "")
    result = _run(linked)
    assert result.returncode == 0, result.stderr
    assert "P probes ejecutados=1" in result.stdout
    status_after_probe = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=linked,
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    status_without_cache = [
        line for line in status_after_probe if "__pycache__" not in line
    ]
    assert status_without_cache == ["?? beta.txt"]

    after_config = subprocess.run(
        ["git", "config", "--list"],
        cwd=primary,
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert after_config == before_config

    mutant = tmp_path / "mutant"
    mutant.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=mutant, check=True)
    mutant_absolute_git_dir = subprocess.run(
        ["git", "-C", str(mutant), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert Path(mutant_absolute_git_dir).resolve() == (primary / ".git").resolve()
    assert not (mutant / ".git").exists()
    if sys.platform.startswith("win"):
        mutant_bare = subprocess.run(
            ["git", "-C", str(mutant), "config", "--get", "core.bare"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert mutant_bare == "true"
