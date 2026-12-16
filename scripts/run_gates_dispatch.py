#!/usr/bin/env python3
"""Dispatch quality gates by deliverable_type from work_plan.md.

Reads .agent/collaboration/work_plan.md, extracts deliverable_type, invokes
the appropriate gate sequence. Fallback to 'code' with warning if missing.

WP-2026-122: Uses runtime.project_root for dynamic project root resolution.

WOT-2026-035d: `main()` parses argv via `build_parser()` BEFORE any gate
runs, so `--help`/`-h` (or invalid argv) exits immediately (SystemExit 0/2)
without reading work_plan.md or invoking run_pytest_safe -- previously
`--help` fell through into the full gate run and clobbered the shared
`last-run.json`.
"""

# The project-root bootstrap must precede the local imports below.
# ruff: noqa: I001

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

# Bootstrap: project root must be on sys.path before importing runtime.project_root.
_PROJECT_ROOT_BOOTSTRAP = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT_BOOTSTRAP) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT_BOOTSTRAP))

from scripts.flight.suite_preflight import (  # noqa: E402
    _diff_files,
    _nodeids_for_file,
    _resolve_default_base,
    _run_git,
    find_related_tests_for_barrier,
)

# WOT-2026-117a: nombre de la variable de exencion, importado desde la unica
# fuente de verdad (el propio gate) para que el nombre nunca diverja entre
# quien lo declara (aqui) y quien lo comprueba (check_manager_role_for_suite).
from scripts.check_manager_role_for_suite import (  # noqa: E402
    SELFCHECK_EXEMPT_ENV as _ROLE_GATE_SELFCHECK_EXEMPT_ENV,
)


def _import_scope_gate():
    """Import scope_gate from the motor .agent/ directory."""
    agent_dir = _PROJECT_ROOT_BOOTSTRAP / ".agent"
    if str(agent_dir) not in sys.path:
        sys.path.insert(0, str(agent_dir))
    import scope_gate as _sg

    return _sg


def _normalize_paths_relative(changed_abs, roots):
    """Map absolute changed paths to repo-relative posix paths under a root.

    Mirrors the pattern from ``scripts/test_selection.py``: each absolute path
    is resolved against the list of known roots (project and motor).  The
    result is a list of relative POSIX paths suitable for prefix matching.

    Handles the directory-new case where ``git status --porcelain -z`` emits a
    trailing-slash entry like ``prompts/`` (a new directory with files inside);
    the resolved absolute path is stripped back to ``prompts`` and kept for
    matching (the trailing slash is informational to git but lost after
    resolve).

    Returns ``[]`` when ``changed_abs`` is ``None`` or empty.
    """
    if not changed_abs:
        return []
    rel_changed = []
    for abs_path in sorted(changed_abs):
        p = Path(abs_path)
        matched = False
        for root in roots:
            if root == p or root in p.parents or str(root) == str(p.parent):
                rel_changed.append(p.relative_to(root).as_posix())
                matched = True
                break
        if not matched:
            # Could not relativize - keep as-is (won't match patterns).
            rel_changed.append(p.as_posix())
    return rel_changed


def resolve_project_root_path() -> Path:
    env_root = os.environ.get("AGENT_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()
    return _PROJECT_ROOT_BOOTSTRAP


def get_collab_dir_path(project_root: Path) -> Path:
    return project_root / ".agent" / "collaboration"


PROJECT_ROOT = resolve_project_root_path()


def resolve_motor_root_path(project_root: Path) -> Path:
    """Resolve motor root: delegates to runtime.motor_link.resolve_motor_root.

    Before: project_root is the resolved destination workspace root.
    During: Imports and calls the canonical helper (runtime.motor_link).
            Falls back to _PROJECT_ROOT_BOOTSTRAP when no
            motor_destination_link.json exists (standalone / motor-as-root).
    After: Returns an absolute, .resolve()-normalised Path. Never returns None.
    """
    from runtime.motor_link import resolve_motor_root as _resolve

    motor_root = _resolve(project_root)
    return motor_root if motor_root is not None else _PROJECT_ROOT_BOOTSTRAP


# WOT-2026-012b: distinguish project root (operational repo_destino) from
# motor root (portable repo with scripts/tests). All motor scripts are invoked
# by absolute path from MOTOR_ROOT; code gates run against AUTHORITY_ROOT.
MOTOR_ROOT = resolve_motor_root_path(PROJECT_ROOT)
MOTOR_SCRIPTS_DIR = MOTOR_ROOT / "scripts"
WORK_PLAN = get_collab_dir_path(PROJECT_ROOT) / "work_plan.md"
_DELIVERABLE_TYPE_RE = re.compile(
    r"^\s*-\s*\*\*deliverable_type:\*\*\s*(\S+)", re.IGNORECASE | re.MULTILINE
)

_VALID = {"code", "documentation", "research", "analysis", "mixed"}


def read_work_plan_content() -> str | None:
    if not WORK_PLAN.exists():
        return None
    return WORK_PLAN.read_text(encoding="utf-8")


def read_deliverable_type() -> str:
    content = read_work_plan_content()
    if content is None:
        print(
            "[dispatch] work_plan.md not found, defaulting to 'code'", file=sys.stderr
        )
        return "code"
    match = _DELIVERABLE_TYPE_RE.search(content)
    if not match:
        print(
            "[dispatch] no deliverable_type declared, defaulting to 'code'",
            file=sys.stderr,
        )
        return "code"
    value = match.group(1).strip().lower()
    if "+" in value:
        print(f"[dispatch] compound '{value}' treated as 'mixed'", file=sys.stderr)
        return "mixed"
    if value not in _VALID:
        print(
            f"[dispatch] unknown type '{value}', defaulting to 'code'", file=sys.stderr
        )
        return "code"
    return value


def read_delivery_authority() -> str:
    content = read_work_plan_content()
    if content is None:
        return "repo_motor"
    _sg = _import_scope_gate()
    return _sg.read_delivery_authority(content, default="repo_motor")


def resolve_authority_root(delivery_authority: str) -> Path:
    if delivery_authority == "repo_destino":
        return PROJECT_ROOT
    return MOTOR_ROOT


def build_project_env(project_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["AGENT_PROJECT_ROOT"] = str(project_root)
    return env


# WOT-2026-058q: el nivel canonico del gate de codigo. Constante y no
# parametrizable a proposito: un gate de codigo que corre menos que la suite
# canonica es un verde formal-falso, y dejarlo configurable invita a degradarlo.
CANONICAL_SUITE_LEVEL = "all"


def run_motor_script(
    script_name: str,
    *args: str,
    project_root: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> int:
    env = None
    if project_root is not None:
        env = build_project_env(project_root)
    if extra_env:
        env = dict(env) if env is not None else os.environ.copy()
        env.update(extra_env)
    return subprocess.run(  # noqa: S603
        [sys.executable, str(MOTOR_SCRIPTS_DIR / script_name), *args],
        cwd=MOTOR_ROOT,
        env=env,
    ).returncode


def has_local_tests(project_root: Path) -> bool:
    """Return True if the project has a local pytest suite to run.

    Before: project_root is a resolved path.
    During: Checks for a ``tests`` directory containing at least one
            ``test_*.py`` or ``*_test.py`` file (structural detection, no pytest
            collection). Host-extends destinos that retired their vendored
            ``tests/`` (WOT-2026-002c A2d) have none.
    After: Returns a bool; no side effects.
    """
    tests_dir = project_root / "tests"
    if not tests_dir.is_dir():
        return False
    for pattern in ("test_*.py", "*_test.py"):
        if next(tests_dir.rglob(pattern), None) is not None:
            return True
    return False


def _run_related_tests_barrier(authority_root: Path, base: str) -> int:
    """Run the focal pytest set for changed ``scripts/*.py`` files.

    Before: ``base`` is a resolved Git revision and ``authority_root`` is the
        repository whose code gates are running.
    During: union ``base..HEAD`` with ``git diff HEAD`` so committed and
        uncommitted changes are selected, then expand related files to
        node-ids and run one direct pytest subprocess before the full suite.
    After: return the focal rc, or zero when no script source changed or no
        related tests exist; report the real head and selection explicitly.

    Known limits: entirely untracked new ``scripts/*.py`` files are invisible
        to both Git diffs; an unborn HEAD lets ``_run_git`` raise its uncaught
        ``RuntimeError``; this additive barrier only inspects ``scripts/*.py``
        and does not replace ``assert_canonical_suite_green`` as the mandatory
        full-suite backstop.
    """
    committed_files = _diff_files(authority_root, base, "HEAD")
    working_tree_output = _run_git(
        authority_root, "diff", "--name-only", "--diff-filter=ACMR", "HEAD"
    )
    working_tree_files = sorted(
        {path.replace("\\", "/") for path in working_tree_output.splitlines() if path}
    )
    changed_files = sorted(set(committed_files) | set(working_tree_files))
    changed_scripts = sorted(
        path
        for path in changed_files
        if path.startswith("scripts/") and path.endswith(".py")
    )
    head = _run_git(authority_root, "rev-parse", "HEAD") or "HEAD"
    if not changed_scripts:
        print(f"RELATED_TESTS no-op head={head} n=0 no scripts/*.py changed")
        return 0

    related_files = find_related_tests_for_barrier(authority_root, changed_scripts)
    nodeids = sorted(
        {
            nodeid
            for path in related_files
            for nodeid in _nodeids_for_file(authority_root, path)
        }
    )
    if not nodeids:
        print(
            f"RELATED_TESTS no-op head={head} n=0 no related tests for "
            f"{' '.join(changed_scripts)}"
        )
        return 0

    result = subprocess.run(  # noqa: S603 - fixed pytest module invocation
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--maxfail=1",
            *nodeids,
        ],
        cwd=authority_root,
        check=False,
    )
    selected = " ".join(nodeids)
    print(
        f"RELATED_TESTS rc={result.returncode} head={head} "
        f"n={len(related_files)} {selected}"
    )
    return result.returncode


def run_code_gates(delivery_authority: str, base: str | None = None) -> int:
    authority_root = resolve_authority_root(delivery_authority)

    # 1. ruff check (linter)
    print("[dispatch] Running ruff check .")
    rc_ruff = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "ruff", "check", "."], cwd=authority_root
    ).returncode
    if rc_ruff != 0:
        return rc_ruff

    # 1b. ruff format --check (formatter): la CI quality-gates lo exige.
    # ruff check (linter) y ruff format son cosas distintas; sin este paso
    # un archivo sin formatear pasa el gate local pero rompe la CI.
    print("[dispatch] Running ruff format --check .")
    rc_fmt = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "ruff", "format", "--check", "."], cwd=authority_root
    ).returncode
    if rc_fmt != 0:
        print("[dispatch] ruff format --check failed: ejecuta 'ruff format .'")
        return rc_fmt

    # WOT-2026-370c: detect regressions in tests importing or invoking changed
    # scripts before paying for the canonical full-suite run. ``main`` always
    # resolves the default base; the direct Python API keeps its historical
    # no-argument compatibility for existing callers.
    if base is not None:
        rc_related = _run_related_tests_barrier(authority_root, base)
        if rc_related != 0:
            return rc_related
    else:
        print(
            "RELATED_TESTS no-op: base no proporcionada en invocacion directa; "
            "main resuelve merge-base(origin/main, HEAD)",
            file=sys.stderr,
        )

    # 2. pytest-safe (skip auditably when the destino has no local tests)
    if has_local_tests(authority_root):
        print("[dispatch] Running pytest-safe")
        # WOT-2026-058q: `--level all` es PARTE del gate, no un adorno.
        # Sin el, `run_pytest_safe` cae a su default `unit` y sella
        # `level=unit` en `last-run.json` -- un ARTEFACTO COMPARTIDO, asi que
        # la corrida SIGUIENTE hereda el sello degradado y falla sin que nadie
        # haya tocado codigo (acoplamiento de ORDEN, medido 2026-08-23 en el
        # cierre de un destino). Es la misma clase de falso-verde formal que
        # WOT-2026-025p documenta: sin `--level all` el verde es unit-only.
        # WOT-2026-117a: declara la exencion del gate de rol-Manager
        # (scripts/check_manager_role_for_suite.py). Este es el self-check
        # del Builder que AGENTS.md nombra explicitamente como exento del
        # protocolo de rol-unico -- la exencion va por INVOCADOR CONOCIDO,
        # no por inferencia sobre TURN.md.
        rc_pytest = run_motor_script(
            "run_pytest_safe.py",
            "--level",
            CANONICAL_SUITE_LEVEL,
            project_root=authority_root,
            extra_env={_ROLE_GATE_SELFCHECK_EXEMPT_ENV: "1"},
        )
        if rc_pytest != 0:
            return rc_pytest
    else:
        print(
            f"[dispatch] No local tests under {authority_root / 'tests'}; "
            "skipping pytest-safe (destino sin tests locales). "
            "CI uses validate-state."
        )

    # 3. conditional pip-audit
    try:
        from scripts.pip_audit_policy import should_run_pip_audit

        run_audit, reason = should_run_pip_audit(PROJECT_ROOT)
    except ImportError:
        run_audit, reason = True, "Fallback: could not import pip_audit_policy"

    if run_audit:
        print(f"[dispatch] Running pip-audit wrapper ({reason})")
        rc_audit = run_motor_script(
            "pip_audit_project.py",
            project_root=authority_root,
        )
        if rc_audit != 0:
            return rc_audit
    else:
        print(f"[dispatch] Skipping pip-audit ({reason})")

    return 0


def run_deliverable_gates() -> int:
    rc = run_motor_script(
        "check_deliverables_exist.py",
        project_root=PROJECT_ROOT,
    )
    return rc


def _resolve_cli_base(
    args: argparse.Namespace | None, authority_root: Path
) -> str | None:
    """Resolve the CLI base, preserving the historical parser mutation seam.

    Before: ``args`` is the namespace from ``build_parser`` or ``None`` only
        in the existing mutation-with-teeth test.
    During: honour ``--base`` or resolve ``merge-base origin/main HEAD``.
    After: return ``None`` only when the real CLI cannot resolve a safe base;
        the mutation seam returns an empty marker for its mocked gate.
    """
    if args is None:
        return ""
    return getattr(args, "base", None) or _resolve_default_base(authority_root, "HEAD")


def _run_code_dispatch(args: argparse.Namespace | None, delivery_authority: str) -> int:
    """Resolve the safe base and run code gates for the CLI path.

    Before: ``args`` has already passed parser validation and the delivery
        authority identifies the repository to gate.
    During: resolve an explicit/default base and fail closed when unavailable.
    After: return the first code-gate rc without entering later barriers.
    """
    authority_root = resolve_authority_root(delivery_authority)
    base = _resolve_cli_base(args, authority_root)
    if base is None:
        print(
            "[dispatch] ERROR: no se pudo resolver base para related-tests "
            "(merge-base origin/main HEAD); use --base <revision>",
            file=sys.stderr,
        )
        return 2
    return run_code_gates(delivery_authority, base)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for this dispatcher.

    Before: none.
    During: declares the optional explicit Git base plus argparse's built-in
        `--help`/`-h`. Kept separate
        from `main()` so it can be constructed and inspected (e.g. in
        tests) without triggering any gate side effect.
    After: returns an `argparse.ArgumentParser`. Calling `.parse_args()`
        with `--help`/`-h` prints usage and raises `SystemExit(0)`
        natively; invalid argv raises `SystemExit(2)`. Neither path
        touches `read_deliverable_type()` or runs any gate.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Dispatch quality gates (ruff, related tests, pytest-safe, pip-audit, "
            "deliverable-existence, contract/naming/backlog barriers) "
            "by the deliverable_type declared in work_plan.md. Invoked "
            "with no arguments, it reads work_plan.md and runs the "
            "corresponding gate sequence immediately."
        )
    )
    parser.add_argument(
        "--base",
        type=str,
        help="revision base for the related-tests barrier; defaults to merge-base(origin/main, HEAD)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: dispatch quality gates by deliverable_type.

    Before: `argv` is the raw CLI argument list. Defaults to `[]` (NOT
        `sys.argv[1:]`) when `None`, so calling `main()` bare -- e.g. from
        another module, from tests, or from the `if __name__ ==
        "__main__"` guard below (which passes `sys.argv[1:]` explicitly) --
        preserves the pre-WOT-2026-035d behavior of dispatching immediately
        with no CLI arguments to parse. No side effect has happened yet.
    During: parses `argv` with `build_parser()` FIRST, before touching
        `read_deliverable_type()` or running any gate. `--help`/`-h` and
        invalid argv are intercepted natively by argparse (`SystemExit(0)`
        / `SystemExit(2)` respectively) and propagate out of `main()`
        without reading work_plan.md or invoking any subprocess -- this is
        the WOT-2026-035d fix: previously `--help` fell through into the
        full gate run (including `run_pytest_safe`, which clobbers the
        shared `last-run.json`). With empty argv (the normal dispatch
        path), parsing succeeds trivially and control proceeds exactly as
        before.
    After: on `--help`/invalid argv, raises `SystemExit` (propagated by
        argparse, not caught here) before any gate runs. Otherwise returns
        the same int return code as before this fix (0 on all gates
        passing, first non-zero gate return code otherwise).
    """
    args = build_parser().parse_args([] if argv is None else argv)

    dtype = read_deliverable_type()
    delivery_authority = read_delivery_authority()
    print(f"[dispatch] deliverable_type='{dtype}'")
    if dtype in ("code", "mixed"):
        rc = _run_code_dispatch(args, delivery_authority)
        if rc != 0:
            return rc
    if dtype in ("documentation", "research", "analysis", "mixed"):
        rc = run_deliverable_gates()
        if rc != 0:
            return rc

    # Contract barrier: verify prompt<->skill alignment (independent of deliverable_type)
    print("[dispatch] Running discover_skills.py --check-contract")
    rc_contract = run_motor_script(
        "discover_skills.py",
        "--check-contract",
        project_root=PROJECT_ROOT,
    )
    if rc_contract != 0:
        print("[dispatch] Contract check FAILED: prompt<->skill alignment broken")
        return rc_contract

    # Naming barrier (WOT-2026-008d / DEC-008D-001): fail closed on a new
    # prompt/skill name outside the versioned convention. Independent of
    # deliverable_type, same pattern as --check-contract.
    print("[dispatch] Running discover_skills.py --check-naming")
    rc_naming = run_motor_script(
        "discover_skills.py",
        "--check-naming",
        project_root=PROJECT_ROOT,
    )
    if rc_naming != 0:
        print("[dispatch] Naming check FAILED: name outside DEC-008D-001 convention")
        return rc_naming

    # Backlog contract barrier (WOT-2026-012b): fail closed on structural or
    # semantic drift in the live queue (Vista rapida table). Independent of
    # deliverable_type. Reads repo_destino backlog via --project-root (PROJECT_ROOT
    # resolves to the active destino through AGENT_PROJECT_ROOT in the launcher).
    print("[dispatch] Running check_backlog_contract.py")
    rc_backlog = run_motor_script(
        "check_backlog_contract.py",
        "--project-root",
        str(PROJECT_ROOT),
        project_root=PROJECT_ROOT,
    )
    if rc_backlog != 0:
        print("[dispatch] Backlog contract check FAILED: live-queue drift")
        return rc_backlog

    # Skill-citations barrier (WOT-2026-043b / M1-A): fail closed on Direction 2
    # (audit_skill_citations) ONLY when the diff touches a prompt<->skill pair
    # or MANIFEST.distribute. Reuses the scope_gate seam already imported above.
    _sg = _import_scope_gate()
    changed_abs = _sg.get_changed_files(
        project_root=PROJECT_ROOT, motor_root=MOTOR_ROOT
    )
    # WOT-2026-043b / M1-A r2: ``get_changed_files`` emits ABSOLUTE paths;
    # matching must use RELATIVE posix paths to work in production.
    changed_rel = _normalize_paths_relative(changed_abs, [PROJECT_ROOT, MOTOR_ROOT])
    if changed_rel and any(
        path == "MANIFEST.distribute"
        or (path.startswith("prompts/") and path.endswith(".md"))
        or (path.startswith("skills/") and path.endswith("SKILL.md"))
        for path in changed_rel
    ):
        print("[dispatch] Running check_distribution_boundary.py --skill-citations")
        rc_citations = run_motor_script(
            "check_distribution_boundary.py",
            "--skill-citations",
            project_root=PROJECT_ROOT,
        )
        if rc_citations != 0:
            print("[dispatch] Skill-citations check FAILED: unexempt or stale citation")
            return rc_citations

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
