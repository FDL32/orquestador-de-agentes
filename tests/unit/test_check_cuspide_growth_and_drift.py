"""Barrier tests de scripts/check_cuspide_growth_and_drift.py (G1 flip).

Cubre los 15 casos del contrato del Manager (Seccion 9 de
`gate_impl_manager_plan.md`). Cada assert mide una transicion real sobre un
repo git temporal: exit code, stderr/stdout o artefacto de telemetria.

G1 flip (2026-10-21): semantica invertida
  - commit-msg BLOCK si grew Y AMBOS ratios <= 1.0x (override no exceptua)
  - commit-msg WARN si grew Y al menos un ratio > 1.0x
  - Override sigue registrado en post-commit telemetria (leitura no revoca)

Hermeticidad (vector git CEM): cada fixture hace `git init` en SU raiz y
`_init_repo` verifica que `git rev-parse --show-toplevel` resuelve a esa misma
raiz. Si el walk-up alcanzara el repo real, el test aborta.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "check_cuspide_growth_and_drift.py"
_GIT = shutil.which("git") or "git"


def _load(name: str, path: Path):
    """Carga un modulo por ruta sin depender del cwd ni del sys.path del repo."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cgd = _load("check_cuspide_growth_and_drift", _SCRIPT)
_MEASURE_SCRIPT = _ROOT / "scripts" / "measure_agents_md_units.py"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_GIT, "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _init_repo(root: Path) -> None:
    """Inicializa un repo temporal y prueba que el toplevel es ESA raiz."""
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "test")
    _git(root, "config", "core.autocrlf", "false")
    probe = _git(root, "rev-parse", "--show-toplevel")
    assert probe.returncode == 0, probe.stderr
    assert Path(probe.stdout.strip()).resolve() == root.resolve(), (
        "walk-up de git alcanzo OTRO repo: el test NO es hermetico"
    )


def _write(root: Path, rel: str, content: str | bytes) -> Path:
    """Escribe con bytes para no introducir CRLF por la traduccion de Python."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8") if isinstance(content, str) else content
    path.write_bytes(raw)
    return path


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    result = _git(root, "commit", "-q", "-m", message)
    assert result.returncode == 0, result.stderr
    rev = _git(root, "rev-parse", "HEAD")
    assert rev.returncode == 0, rev.stderr
    return rev.stdout.strip()


def _seed(root: Path, agents: str, claude: str = "@AGENTS.md\n") -> str:
    """Baseline con AGENTS.md/CLAUDE.md ya commiteados (sin hooks de fixture)."""
    _write(root, "AGENTS.md", agents)
    _write(root, "CLAUDE.md", claude)
    return _commit_all(root, "baseline")


def _message(root: Path, text: str) -> Path:
    return _write(root, ".git/COMMIT_EDITMSG_TEST", text)


def _run(root: Path, phase: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--phase",
            phase,
            "--repo-root",
            str(root),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _extract_numbers(text: str) -> list[str]:
    return re.findall(
        r"(?:delta_bytes|delta_chars|ratio_codex_post|ratio_cc_post)="
        r"([+-]?[0-9.]+)",
        text,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _init_repo(tmp_path)
    return tmp_path


# ---------------------------------------------------------------- casos 1-3
def test_no_cuspide_touch_is_silent(repo: Path) -> None:
    """Caso 1: un commit de otro fichero no emite la marca del guard."""
    _seed(repo, "a" * 100)
    _write(repo, "other.txt", "x\n")
    _git(repo, "add", "other.txt")
    message = _message(repo, "touch other")

    pre = _run(repo, "pre-commit")
    assert pre.returncode == 0, pre.stderr
    assert cgd.MARKER not in pre.stdout + pre.stderr

    commit_msg = _run(repo, "commit-msg", str(message))
    assert commit_msg.returncode == 0, commit_msg.stderr
    assert cgd.MARKER not in commit_msg.stdout + commit_msg.stderr


def test_reduction_is_silent(repo: Path) -> None:
    """Caso 2: reducir ambos gates no dispara growth."""
    _seed(repo, "a" * 33000)
    _write(repo, "AGENTS.md", "a" * 32000)
    _git(repo, "add", "AGENTS.md")
    message = _message(repo, "reduce")

    for phase, extra in (("pre-commit", ()), ("commit-msg", (str(message),))):
        result = _run(repo, phase, *extra)
        assert result.returncode == 0, result.stderr
        # La reduccion no dispara growth. pre-commit puede emitir ademas el
        # WARN de drift (solo AGENTS.md tocado, capa 2 no), que no habla de
        # deltas; commit-msg es silencioso.
        assert "delta_bytes" not in result.stderr
        assert "BLOCK" not in result.stderr


def test_growth_over_ratio_blocks_without_override(repo: Path) -> None:
    """Caso 3 (WOT-2026-116a): growth sobre-ratio, en deuda, sin override ->
    BLOCK, exit 1 ("no crecer nunca, incluso en deuda"; antes era WARN)."""
    _seed(repo, "a" * 33000)
    _write(repo, "AGENTS.md", "a" * 33001)
    _git(repo, "add", "AGENTS.md")
    message = _message(repo, "grow")

    result = _run(repo, "commit-msg", str(message))
    assert result.returncode == 1, result.stderr
    assert "delta_bytes" in result.stderr
    assert "ratio_codex_post" in result.stderr
    assert "BLOCK" in result.stderr
    assert "en deuda" in result.stderr


def test_growth_over_ratio_blocks_even_with_valid_override(repo: Path) -> None:
    """Caso 3b (WOT-2026-116a): growth sobre-ratio CON override valido
    (marcador + REASON no vacio) -> BLOCK, exit 1. "No crecer nunca, incluso
    en deuda" es literal: el override nunca exceptua este escalon, ni
    siquiera cuando esta sintacticamente bien formado."""
    _seed(repo, "a" * 33000)
    _write(repo, "AGENTS.md", "a" * 33001)
    _git(repo, "add", "AGENTS.md")
    text = (
        "grow over cap\n\n"
        "GATE-OVERRIDE: cuspide_growth\n"
        "REASON: fixture override valido\n"
        "AFFECTED: codex_bytes\n"
    )
    message = _message(repo, text)

    result = _run(repo, "commit-msg", str(message))
    assert result.returncode == 1, result.stderr
    assert "BLOCK" in result.stderr
    assert "en deuda" in result.stderr


# ---------------------------------------------------------------- casos 4-6
def test_override_no_longer_excepts_in_cap(repo: Path) -> None:
    """Caso 4 (G1 flip): growth dentro de caps con override -> BLOCK, exit 1.
    Override ya no exceptua el bloqueo cuando ambos ratios <= 1.0x.
    post-commit sigue registrando telemetria."""
    _seed(repo, "a" * 100)
    _write(repo, "AGENTS.md", "a" * 110)
    _git(repo, "add", "AGENTS.md")
    text = (
        "grow within caps\n\n"
        "GATE-OVERRIDE: cuspide_growth\n"
        "REASON: fixture override\n"
        "AFFECTED: codex_bytes\n"
    )
    message = _message(repo, text)

    commit_msg = _run(repo, "commit-msg", str(message))
    assert commit_msg.returncode == 1, commit_msg.stderr
    assert "BLOCK" in commit_msg.stderr
    assert (
        "override" not in commit_msg.stderr.lower()
        or "ya no exceptua" in commit_msg.stderr
    )

    assert _git(repo, "commit", "-q", "-F", str(message)).returncode == 0
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    post = _run(repo, "post-commit")
    assert post.returncode == 0, post.stderr

    audit = repo / ".agent/runtime/cuspide_growth_overrides.jsonl"
    lines = audit.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["event"] == "cuspide_override"
    assert entry["commit"] == sha
    assert entry["reason"] == "fixture override"
    assert entry["affected"] == "codex_bytes"
    assert entry["delta_bytes"] == 10
    assert entry["delta_chars"] == 10


def test_growth_within_caps_blocks(repo: Path) -> None:
    """Caso 5 (G1 flip): growth con ambos ratio_post <= 1.0 -> BLOCK, exit 1."""
    _seed(repo, "a" * 100)
    _write(repo, "AGENTS.md", "a" * 110)
    _git(repo, "add", "AGENTS.md")
    message = _message(repo, "small grow")

    result = _run(repo, "commit-msg", str(message))
    assert result.returncode == 1, result.stderr
    assert "BLOCK" in result.stderr
    assert "ratio_codex_post" in result.stderr


@pytest.mark.parametrize(
    "text",
    [
        "grow\n\nGATE-OVERRIDE: cuspide_growth\n",
        "grow\n\nGATE-OVERRIDE: cuspide_growth\nREASON:   \n",
    ],
)
def test_override_without_reason_over_ratio_blocks(repo: Path, text: str) -> None:
    """Caso 6 (WOT-2026-116a): over_ratio + marcador roto -> BLOCK (rc=1).
    Over_ratio ya no usa override; bloquea sin consultar el mensaje."""
    _seed(repo, "a" * 33000)
    _write(repo, "AGENTS.md", "a" * 33001)
    _git(repo, "add", "AGENTS.md")
    message = _message(repo, text)

    result = _run(repo, "commit-msg", str(message))
    assert result.returncode == 1, result.stderr
    assert "BLOCK" in result.stderr


# ---------------------------------------------------------------- casos 7-10
def test_pre_commit_is_early_warning_never_blocks(repo: Path) -> None:
    """Caso 7: growth sobre-ratio en pre-commit -> exit 0 + gramatica."""
    _seed(repo, "a" * 33000)
    _write(repo, "AGENTS.md", "a" * 33001)
    _git(repo, "add", "AGENTS.md")

    result = _run(repo, "pre-commit")
    assert result.returncode == 0, result.stderr
    assert "EARLY WARNING" in result.stderr


def test_pre_commit_and_commit_msg_measure_the_same_index(repo: Path) -> None:
    """Caso 8 (WOT-2026-116a): paridad de numeros entre pre-commit y commit-msg.
    pre-commit sigue sin bloquear (early warning); commit-msg ahora BLOQUEA
    tambien el over_ratio data (escalon "no crecer nunca, incluso en deuda").
    Las metricas numericas deben coincidir en ambas fases con independencia
    de quien bloquea."""
    _seed(repo, "a" * 33000)
    _write(repo, "AGENTS.md", "a" * 33001)
    _git(repo, "add", "AGENTS.md")
    message = _message(repo, "grow")

    pre = _run(repo, "pre-commit")
    commit_msg = _run(repo, "commit-msg", str(message))
    assert pre.returncode == 0, pre.stderr
    assert commit_msg.returncode == 1, commit_msg.stderr
    assert _extract_numbers(pre.stderr) == _extract_numbers(commit_msg.stderr)
    assert _extract_numbers(pre.stderr), "la fase no imprimio metricas"


def test_measurement_reads_the_index_not_the_working_tree(repo: Path) -> None:
    """Caso 9: sin `git add` la medicion no cambia; tras add, si."""
    _seed(repo, "a" * 100)
    before = cgd.measure_snapshot("INDEX", repo)
    assert before.agents_bytes == 100

    _write(repo, "AGENTS.md", "a" * 200)
    unstaged = cgd.measure_snapshot("INDEX", repo)
    assert unstaged.agents_bytes == before.agents_bytes == 100

    _git(repo, "add", "AGENTS.md")
    staged = cgd.measure_snapshot("INDEX", repo)
    assert staged.agents_bytes == 200


def test_crlf_working_tree_measures_the_lf_blob(repo: Path) -> None:
    """Caso 10: CRLF en el working tree no altera el blob medido."""
    _seed(repo, "line\n")
    before = cgd.measure_snapshot("INDEX", repo)
    assert before.agents_bytes == 5

    _write(repo, "AGENTS.md", b"line\r\n")
    after = cgd.measure_snapshot("INDEX", repo)
    assert after.agents_bytes == before.agents_bytes == 5
    assert (repo / "AGENTS.md").read_bytes() == b"line\r\n"


# ---------------------------------------------------------------- casos 11-12
def test_first_commit_without_parent_is_fail_safe(tmp_path: Path) -> None:
    """Caso 11: primer commit (sin HEAD/HEAD^) no lanza traceback."""
    _init_repo(tmp_path)
    _write(tmp_path, "AGENTS.md", "a" * 100)
    _write(tmp_path, "CLAUDE.md", "@AGENTS.md\n")
    _git(tmp_path, "add", "-A")

    pre = _run(tmp_path, "pre-commit")
    assert pre.returncode == 0
    assert "Traceback" not in pre.stdout + pre.stderr

    assert _git(tmp_path, "commit", "-q", "-m", "first").returncode == 0
    post = _run(tmp_path, "post-commit")
    assert post.returncode == 0
    assert "Traceback" not in post.stdout + post.stderr


def test_override_inside_a_comment_is_ignored(repo: Path) -> None:
    """Caso 12 (WOT-2026-116a): override comentado ignorado; over_ratio ->
    BLOCK igual que sin override (commit-msg no consulta el mensaje para
    decidir en ninguno de los dos escalones; antes del ticket era WARN)."""
    _seed(repo, "a" * 33000)
    _write(repo, "AGENTS.md", "a" * 33001)
    _git(repo, "add", "AGENTS.md")
    message = _message(
        repo,
        "grow\n\n# GATE-OVERRIDE: cuspide_growth\n# REASON: fake\n",
    )

    result = _run(repo, "commit-msg", str(message))
    assert result.returncode == 1, result.stderr
    assert "BLOCK" in result.stderr
    assert "en deuda" in result.stderr


# ---------------------------------------------------------------- caso 13
def test_drift_layer2_only_warns(repo: Path) -> None:
    """Caso 13a: solo capa 2 -> WARN drift, exit 0."""
    _seed(repo, "a" * 100)
    _write(repo, ".agent/rules/common/x.md", "rule\n")
    _git(repo, "add", ".agent/rules/common/x.md")

    result = _run(repo, "pre-commit")
    assert result.returncode == 0, result.stderr
    assert "WARN drift" in result.stderr
    assert ".agent/rules/common/x.md" in result.stderr


def test_drift_only_cuspide_uses_growth_path(repo: Path) -> None:
    """Caso 13b: solo cuspide -> el camino de growth decide el mensaje."""
    _seed(repo, "a" * 100)
    _write(repo, "AGENTS.md", "a" * 105)
    _git(repo, "add", "AGENTS.md")

    result = _run(repo, "pre-commit")
    assert result.returncode == 0, result.stderr
    assert "delta_bytes=+5" in result.stderr


def test_drift_both_sides_is_silent(repo: Path) -> None:
    """Caso 13c: cuspide + capa 2 juntas -> sin WARN de drift."""
    _seed(repo, "a" * 100)
    _write(repo, "AGENTS.md", "a" * 105)
    _write(repo, ".agent/rules/common/x.md", "rule\n")
    _git(repo, "add", "AGENTS.md", ".agent/rules/common/x.md")

    result = _run(repo, "pre-commit")
    assert result.returncode == 0, result.stderr
    assert "drift" not in result.stderr.lower()


# ---------------------------------------------------------------- casos 14-15
def test_import_outside_historical_regex_blocks(tmp_path: Path) -> None:
    """Caso 14 (WOT-2026-116a): import over-cap -> BLOCK (antes era WARN)."""
    _init_repo(tmp_path)
    _write(tmp_path, "CLAUDE.md", "@docs/protocol/x.md\n")
    _write(tmp_path, "docs/protocol/x.md", "y" * 40050)
    _commit_all(tmp_path, "baseline")

    _write(tmp_path, "docs/protocol/x.md", "y" * 40051)
    _git(tmp_path, "add", "docs/protocol/x.md")
    message = _message(tmp_path, "grow imported file")

    result = _run(tmp_path, "commit-msg", str(message))
    assert result.returncode == 1, result.stderr
    assert "delta_chars=+1" in result.stderr
    assert "ratio_cc_post=" in result.stderr
    assert "BLOCK" in result.stderr


# ------------------------------------------------- WOT-2026-116a (merge-base)
def test_post_commit_measures_against_merge_base_not_immediate_parent(
    repo: Path,
) -> None:
    """post-commit debe comparar contra el merge-base real con `origin/main`,
    no contra HEAD^: tras un rebase o varios commits locales, HEAD^ puede no
    ser el punto de divergencia, y comparar solo contra el padre inmediato
    deja fuera el growth repartido entre commits intermedios."""
    _seed(repo, "a" * 100)
    # Fija origin/main en la baseline (simula el punto de divergencia real).
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)

    # Commit intermedio: crece 5 bytes (simula "varios commits locales" tras
    # el fork de origin/main, o el resultado visible de un rebase).
    _write(repo, "AGENTS.md", "a" * 105)
    _git(repo, "add", "AGENTS.md")
    _commit_all(repo, "intermediate grow")

    # Commit final con override: crece otros 5 bytes. HEAD^ es el commit
    # intermedio (delta=5), pero el merge-base real con origin/main es la
    # baseline (delta acumulado=10).
    _write(repo, "AGENTS.md", "a" * 110)
    _git(repo, "add", "AGENTS.md")
    text = "final grow\n\nGATE-OVERRIDE: cuspide_growth\nREASON: fixture merge-base\n"
    message = _message(repo, text)
    assert _git(repo, "commit", "-q", "-F", str(message)).returncode == 0
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    parent_sha = _git(repo, "rev-parse", "HEAD^").stdout.strip()
    assert parent_sha != base_sha, "el padre inmediato no debe ser la baseline"

    post = _run(repo, "post-commit")
    assert post.returncode == 0, post.stderr

    audit = repo / ".agent/runtime/cuspide_growth_overrides.jsonl"
    lines = audit.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["commit"] == sha
    assert entry["pre_ref"] == base_sha, (
        "post-commit debio usar el merge-base real, no HEAD^"
    )
    assert entry["delta_bytes"] == 10, (
        "delta acumulado desde el merge-base (100->110), no desde HEAD^ (105->110=5)"
    )
    assert entry["delta_chars"] == 10


def test_post_commit_falls_back_to_parent_without_origin_main(repo: Path) -> None:
    """Sin `origin/main` resoluble (remoto ausente, fixture hermetico), post-
    commit degrada a HEAD^ -- mismo comportamiento que antes de WOT-2026-116a."""
    _seed(repo, "a" * 100)
    _write(repo, "AGENTS.md", "a" * 110)
    _git(repo, "add", "AGENTS.md")
    text = (
        "grow without origin/main\n\n"
        "GATE-OVERRIDE: cuspide_growth\n"
        "REASON: fixture fallback\n"
    )
    message = _message(repo, text)
    assert _git(repo, "commit", "-q", "-F", str(message)).returncode == 0

    post = _run(repo, "post-commit")
    assert post.returncode == 0, post.stderr

    audit = repo / ".agent/runtime/cuspide_growth_overrides.jsonl"
    entry = json.loads(audit.read_text(encoding="utf-8").splitlines()[0])
    assert entry["pre_ref"] == "HEAD^"
    assert entry["delta_bytes"] == 10


def test_guard_is_wired_by_config_and_classifier() -> None:
    """Caso 15: el guard real sale WIRED y el clasificador distingue manual."""
    run = subprocess.run(
        [sys.executable, str(_ROOT / "scripts" / "check_guard_wiring.py")],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert run.returncode == 0, run.stdout + run.stderr

    data = yaml.safe_load(
        (_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    assert "post-commit" in data["default_install_hook_types"]
    hooks = {
        hook["id"]: hook for repo in data["repos"] for hook in repo.get("hooks", [])
    }
    cgw = _load("check_guard_wiring", _ROOT / "scripts" / "check_guard_wiring.py")
    ids = (
        "check-cuspide-growth-warn",
        "check-cuspide-growth-gate",
        "check-cuspide-growth-audit",
    )
    for hook_id in ids:
        hook = hooks[hook_id]
        assert cgw._hook_fires(hook, None, ["AGENTS.md"]) is True
        manual = dict(hook)
        manual["stages"] = ["manual"]
        assert cgw._hook_fires(manual, None, ["AGENTS.md"]) is False


def test_autoloaded_rule_snapshot_matches_working_tree_measurement(
    tmp_path: Path,
) -> None:
    """a-01: tras commitear la fixture, gate Git y medidor coinciden."""
    _init_repo(tmp_path)
    _write(tmp_path, "AGENTS.md", "agents\n")
    _write(tmp_path, "CLAUDE.md", "@AGENTS.md\n")
    _write(tmp_path, ".claude/rules/startup.md", "# startup\n" + "x" * 37)
    _write(
        tmp_path,
        ".claude/rules/conditional.md",
        "---\npaths:\n  - 'src/**'\n---\n" + "y" * 41,
    )
    _commit_all(tmp_path, "baseline")

    measure = _load("measure_md_units_ticket", _MEASURE_SCRIPT)
    gate = cgd.measure_snapshot("HEAD", tmp_path)
    index = cgd.measure_snapshot("INDEX", tmp_path)
    closure = measure.resolve_closure(tmp_path / "CLAUDE.md")
    measured = measure.gates(
        (tmp_path / "AGENTS.md").read_bytes(),
        closure + measure.autoloaded_rules(tmp_path),
    )

    assert gate.claude_chars == index.claude_chars == measured["claude_chars"]
    assert ".claude/rules/startup.md" in gate.cuspide_files
    assert ".claude/rules/conditional.md" not in gate.cuspide_files


def test_commit_msg_blocks_growth_of_autoloaded_rule_over_cap(tmp_path: Path) -> None:
    """a-02: crecer solo una regla sin paths por encima del cap bloquea."""
    _init_repo(tmp_path)
    _write(tmp_path, "AGENTS.md", "agents\n")
    _write(tmp_path, "CLAUDE.md", "@AGENTS.md\n")
    _write(tmp_path, ".claude/rules/startup.md", "small\n")
    _commit_all(tmp_path, "baseline")

    _write(tmp_path, ".claude/rules/startup.md", "x" * 40001)
    _git(tmp_path, "add", ".claude/rules/startup.md")
    changed = _git(tmp_path, "diff", "--cached", "--name-only")
    assert changed.stdout.splitlines() == [".claude/rules/startup.md"]
    message = _message(tmp_path, "grow startup rule")

    result = _run(tmp_path, "commit-msg", str(message))

    assert result.returncode == 1, result.stderr
    assert "delta_chars" in result.stderr
    assert "BLOCK" in result.stderr


def test_conditional_rule_is_excluded_from_gate_and_measurement(tmp_path: Path) -> None:
    """a-03: una regla con paths no suma chars en gate ni medidor."""
    _init_repo(tmp_path)
    _write(tmp_path, "AGENTS.md", "agents\n")
    _write(tmp_path, "CLAUDE.md", "@AGENTS.md\n")
    _write(
        tmp_path,
        ".claude/rules/conditional.md",
        "---\npaths:\n  - 'src/**'\n---\n" + "z" * 200,
    )
    _commit_all(tmp_path, "baseline")

    measure = _load("measure_md_units_conditional", _MEASURE_SCRIPT)
    gate = cgd.measure_snapshot("HEAD", tmp_path)
    closure = measure.resolve_closure(tmp_path / "CLAUDE.md")
    measured = measure.gates(
        (tmp_path / "AGENTS.md").read_bytes(),
        closure + measure.autoloaded_rules(tmp_path),
    )
    expected = sum(len(path.read_text(encoding="utf-8")) for path in closure)

    assert gate.claude_chars == expected
    assert measured["claude_chars"] == expected
    assert ".claude/rules/conditional.md" not in gate.cuspide_files


def test_autoloaded_rule_blob_errors_are_measurement_errors(tmp_path: Path) -> None:
    """a-04: blob ausente o no UTF-8 no cierre de reglas falla cerrado."""
    _init_repo(tmp_path)
    _write(tmp_path, "AGENTS.md", "agents\n")
    _write(tmp_path, "CLAUDE.md", "@AGENTS.md\n")
    _write(tmp_path, ".claude/rules/bad.md", b"\xff\xfe")
    _commit_all(tmp_path, "baseline")

    files = set(cgd._source_files(tmp_path, "HEAD"))
    with pytest.raises(cgd.MeasurementError, match="no UTF-8"):
        cgd._autoloaded_rules_chars(tmp_path, "HEAD", files)

    files.remove(".claude/rules/bad.md")
    files.add(".claude/rules/missing.md")
    with pytest.raises(cgd.MeasurementError, match="ilegible"):
        cgd._autoloaded_rules_chars(tmp_path, "HEAD", files)


def test_imported_autoloaded_rule_is_not_counted_twice(tmp_path: Path) -> None:
    """Regresion: una rule importada por CLAUDE.md no duplica sus chars."""
    _init_repo(tmp_path)
    _write(tmp_path, "AGENTS.md", "agents\n")
    _write(
        tmp_path,
        "CLAUDE.md",
        "@AGENTS.md\n@.claude/rules/imported.md\n",
    )
    _write(tmp_path, ".claude/rules/imported.md", "r" * 67)
    _commit_all(tmp_path, "baseline")

    files = set(cgd._source_files(tmp_path, "HEAD"))
    _, closure_chars = cgd._closure(tmp_path, "HEAD", files)
    snapshot = cgd.measure_snapshot("HEAD", tmp_path)

    assert snapshot.claude_chars == closure_chars
