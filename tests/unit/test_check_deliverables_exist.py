from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = PROJECT_ROOT / "scripts" / "check_deliverables_exist.py"


def _run_with_plan(
    plan_content: str, project_root: Path, motor_root: Path | None = None
) -> tuple[int, str]:
    plan_dir = project_root / ".agent" / "collaboration"
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "work_plan.md").write_text(plan_content, encoding="utf-8")

    env = os.environ.copy()
    env["TEST_PROJECT_ROOT"] = str(project_root)
    if motor_root is not None:
        env["TEST_MOTOR_ROOT"] = str(motor_root)

    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=project_root,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.returncode, result.stdout + result.stderr


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in ("AGENT_PROJECT_ROOT", "TEST_PROJECT_ROOT", "TEST_MOTOR_ROOT"):
        env.pop(key, None)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
    )


def test_all_declared_paths_exist(tmp_path):
    existing = tmp_path / "existing.txt"
    existing.write_text("ok", encoding="utf-8")
    plan = "## Deliverables\n- `existing.txt` something\n"
    code, _ = _run_with_plan(plan, tmp_path)
    assert code == 0


def test_help_exposes_real_cli_usage_and_overrides():
    result = _run_cli("--help")

    assert result.returncode == 0
    assert "usage:" in result.stdout
    assert "--work-plan" in result.stdout
    assert "--project-root" in result.stdout
    assert "Active work_plan.md not found" not in result.stdout


def test_project_root_override_selects_its_default_work_plan(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("ok", encoding="utf-8")
    plan_dir = tmp_path / ".agent" / "collaboration"
    plan_dir.mkdir(parents=True)
    (plan_dir / "work_plan.md").write_text(
        "## Deliverables\n- `target.txt`\n", encoding="utf-8"
    )

    result = _run_cli("--project-root", str(tmp_path))

    assert result.returncode == 0, result.stdout + result.stderr


def test_work_plan_override_selects_explicit_plan(tmp_path):
    default_root = tmp_path / "default"
    default_plan_dir = default_root / ".agent" / "collaboration"
    default_plan_dir.mkdir(parents=True)
    (default_root / "default.txt").write_text("ok", encoding="utf-8")
    (default_plan_dir / "work_plan.md").write_text(
        "## Deliverables\n- `default.txt`\n", encoding="utf-8"
    )
    explicit_plan = tmp_path / "explicit.md"
    explicit_plan.write_text(
        "## Deliverables\n- `missing-from-explicit-plan.txt`\n",
        encoding="utf-8",
    )

    result = _run_cli(
        "--project-root", str(default_root), "--work-plan", str(explicit_plan)
    )

    assert result.returncode == 1
    assert "missing-from-explicit-plan.txt" in result.stdout


def test_missing_deliverable_detected(tmp_path):
    plan = "## Deliverables\n- `does_not_exist.md` description\n"
    code, output = _run_with_plan(plan, tmp_path)
    assert code == 1
    assert "does_not_exist.md" in output


def test_work_plan_without_deliverables_section(tmp_path):
    plan = "# Just metadata, no deliverables section\n"
    code, _ = _run_with_plan(plan, tmp_path)
    assert code == 0


def _toy_motor(tmp_path: Path) -> Path:
    """Build the minimal copied motor used by the process-level checks.

    Before: The test needs an isolated motor whose script derives its own root.
    During: Copies only the runtime files required by the script and creates
        an empty runtime package plus the nested scripts directory.
    After: Returns the resolved path to the toy motor.
    """
    motor = tmp_path / "motor"
    (motor / "scripts" / "sub").mkdir(parents=True)
    (motor / "runtime").mkdir()
    (motor / ".agent").mkdir()
    shutil.copyfile(SCRIPT, motor / "scripts" / "check_deliverables_exist.py")
    for relative_path in (
        Path("runtime/project_root.py"),
        Path("runtime/motor_link.py"),
        Path(".agent/scope_gate.py"),
    ):
        destination = motor / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / relative_path, destination)
    (motor / "runtime" / "__init__.py").write_text("", encoding="ascii")
    return motor.resolve()


def _toy_destination(tmp_path: Path) -> tuple[Path, Path]:
    """Create a destination beside the toy motor with one absent deliverable.

    Before: The process tests need a cwd outside the derived toy motor root.
    During: Creates the sibling destination and its active plan with a missing
        relative deliverable.
    After: Returns the resolved toy motor and destination paths.
    """
    motor = _toy_motor(tmp_path)
    destination = tmp_path / "fuera"
    plan_dir = destination / ".agent" / "collaboration"
    plan_dir.mkdir(parents=True)
    (plan_dir / "work_plan.md").write_text(
        "## Deliverables\n- `falta.txt`\n", encoding="ascii"
    )
    return motor, destination.resolve()


def _toy_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build the isolated environment required by toy motor processes.

    Before: The caller may provide environment overrides for one process case.
    During: Removes project-root variables and PYTHONPATH, then disables bytecode
        output and applies the requested overrides.
    After: Returns a fresh environment mapping for subprocess execution.
    """
    env = os.environ.copy()
    for key in (
        "AGENT_PROJECT_ROOT",
        "TEST_PROJECT_ROOT",
        "TEST_MOTOR_ROOT",
        "PYTHONPATH",
    ):
        env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    return env


def _run_toy(
    toy: Path,
    cwd: Path,
    *args: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the copied checker with the isolated environment contract.

    Before: The caller supplies the toy motor, cwd, CLI arguments, and optional
        environment overrides.
    During: Removes project-root test variables, disables bytecode output, and
        captures the checker process output as text.
    After: Returns the completed process without altering the parent process.
    """
    env = _toy_env(extra_env)
    script = toy / "scripts" / "check_deliverables_exist.py"
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.mark.parametrize("folder", ["fuera", "motor2"])
def test_068r_c01_derived_root_outside_motor_is_not_measurable(
    tmp_path: Path, folder: str
) -> None:
    """Reject a derived root when the process cwd is outside the toy motor.

    Before: A toy motor and an outside folder have an absent declared file.
    During: Runs the checker without root variables or root arguments.
    After: Returns rc 2 without any deliverable verdict text.
    """
    motor = _toy_motor(tmp_path)
    cwd = tmp_path / folder
    plan_dir = cwd / ".agent" / "collaboration"
    plan_dir.mkdir(parents=True)
    (plan_dir / "work_plan.md").write_text(
        "## Deliverables\n- `falta.txt`\n", encoding="ascii"
    )
    result = _run_toy(motor, cwd)

    assert result.returncode == 2
    combined = result.stdout + result.stderr
    assert "NO MEDIBLE: raiz derivada" in result.stderr
    assert all(
        text not in combined for text in ("Checking", "SUCCESS", "ERROR", "not found")
    )


def test_068r_c02_message_names_root_cwd_and_fix(tmp_path: Path) -> None:
    """Report the derived root, resolved cwd, and both supported fixes.

    Before: The toy motor is launched from its outside sibling destination.
    During: Runs without any project-root variable or argument.
    After: Returns one precise diagnostic line with actionable root details.
    """
    motor, destination = _toy_destination(tmp_path)
    result = _run_toy(motor, destination)

    lines = result.stderr.strip().splitlines()
    assert result.returncode == 2
    assert len(lines) == 1
    assert str(motor.resolve()) in lines[0]
    assert str(destination.resolve()) in lines[0]
    assert "--project-root" in lines[0]
    assert "AGENT_PROJECT_ROOT" in lines[0]
    assert "[SKIP]" not in lines[0]


@pytest.mark.parametrize("value", ["", "   "])
def test_068r_c03_blank_variable_counts_as_absent(tmp_path: Path, value: str) -> None:
    """Treat a blank AGENT_PROJECT_ROOT like an absent variable.

    Before: The checker is launched outside a toy motor with a blank variable.
    During: Supplies either an empty or whitespace-only AGENT_PROJECT_ROOT.
    After: Returns rc 2 with the derived-root diagnostic.
    """
    motor, destination = _toy_destination(tmp_path)
    result = _run_toy(
        motor,
        destination,
        extra_env={"AGENT_PROJECT_ROOT": value},
    )

    assert result.returncode == 2
    assert "NO MEDIBLE: raiz derivada" in result.stderr


def test_068r_c04_explicit_work_plan_does_not_exempt(tmp_path: Path) -> None:
    """Keep an explicit work plan from exempting an unrooted invocation.

    Before: The outside destination has an explicit plan and no root setting.
    During: Passes that plan to the checker from outside the toy motor.
    After: Returns rc 2 with the derived-root diagnostic.
    """
    motor, destination = _toy_destination(tmp_path)
    plan = destination / ".agent" / "collaboration" / "work_plan.md"
    result = _run_toy(motor, destination, "--work-plan", str(plan))

    assert result.returncode == 2
    assert "NO MEDIBLE: raiz derivada" in result.stderr


@pytest.mark.parametrize(
    "via",
    ["project_root_arg", "agent_variable", "test_variable", "arg_over_bad_variable"],
)
def test_068r_c05_declared_root_is_respected(tmp_path: Path, via: str) -> None:
    """Honor each declared-root channel when launched outside the motor.

    Before: The outside destination contains a plan with one absent file.
    During: Selects one of the explicit argument or environment-root paths.
    After: Returns rc 1 and reports the missing deliverable.
    """
    motor, destination = _toy_destination(tmp_path)
    missing_root = tmp_path / "missing-root"
    args: tuple[str, ...] = ()
    extra_env: dict[str, str] = {}
    if via == "project_root_arg":
        args = ("--project-root", str(destination))
    elif via == "agent_variable":
        extra_env["AGENT_PROJECT_ROOT"] = str(destination)
    elif via == "test_variable":
        extra_env["TEST_PROJECT_ROOT"] = str(destination)
    else:
        args = ("--project-root", str(destination))
        extra_env["AGENT_PROJECT_ROOT"] = str(missing_root)

    result = _run_toy(motor, destination, *args, extra_env=extra_env)

    assert result.returncode == 1
    assert "falta.txt" in result.stdout + result.stderr


@pytest.mark.parametrize("subfolder", ["", "scripts/sub"])
def test_068r_c06_inside_motor_is_unchanged(tmp_path: Path, subfolder: str) -> None:
    """Keep derived-root behavior unchanged inside the toy motor tree.

    Before: The toy motor has no root variables and may run from a subfolder.
    During: Launches from the motor root or its scripts/sub child.
    After: Returns rc 0 and reports the searched plan path without NO MEDIBLE.
    """
    motor = _toy_motor(tmp_path)
    cwd = motor / subfolder
    result = _run_toy(motor, cwd)
    searched_plan = motor / ".agent" / "collaboration" / "work_plan.md"

    assert result.returncode == 0
    assert str(searched_plan.resolve()) in result.stderr
    assert "NO MEDIBLE" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "via", ["project_root_arg", "agent_variable", "test_variable", "file_as_root"]
)
def test_068r_c07_missing_declared_root_fails(tmp_path: Path, via: str) -> None:
    """Reject declared roots that are missing or resolve to a file.

    Before: The requested root is either absent on disk or is a regular file.
    During: Passes that root through each supported declaration channel.
    After: Returns rc 2 and names the non-directory root in stderr.
    """
    motor = _toy_motor(tmp_path)
    cwd = tmp_path / "fuera"
    cwd.mkdir()
    root = tmp_path / "missing-root"
    args: tuple[str, ...] = ()
    extra_env: dict[str, str] = {}
    if via == "project_root_arg":
        args = ("--project-root", str(root))
    elif via == "agent_variable":
        extra_env["AGENT_PROJECT_ROOT"] = str(root)
    elif via == "test_variable":
        extra_env["TEST_PROJECT_ROOT"] = str(root)
    else:
        root = tmp_path / "root-file"
        root.write_text("not a directory", encoding="ascii")
        args = ("--project-root", str(root))

    result = _run_toy(motor, cwd, *args, extra_env=extra_env)

    assert result.returncode == 2
    assert "la raiz declarada no es un directorio" in result.stderr
    assert str(root.resolve()) in result.stderr


def test_068r_c08_existing_root_without_plan_stays_green(tmp_path: Path) -> None:
    """Keep an existing declared root without a plan as a green fallback.

    Before: An empty destination directory exists beside the toy motor.
    During: Declares that destination as the project root from an outside cwd.
    After: Returns rc 0 and reports the searched default plan path.
    """
    motor = _toy_motor(tmp_path)
    destination = tmp_path / "vacio"
    destination.mkdir()
    result = _run_toy(motor, tmp_path, "--project-root", str(destination))
    searched_plan = destination / ".agent" / "collaboration" / "work_plan.md"

    assert result.returncode == 0
    assert str(searched_plan.resolve()) in result.stderr


@pytest.mark.parametrize("mode", ["import", "help"])
def test_068r_c09_import_and_help_do_not_check(tmp_path: Path, mode: str) -> None:
    """Avoid root measurability checks during import and argparse help.

    Before: The copied checker is used from outside its toy motor without roots.
    During: Imports the module or invokes its --help path as a subprocess.
    After: Returns rc 0 without NO MEDIBLE, with usage text for help mode.
    """
    motor = _toy_motor(tmp_path)
    cwd = tmp_path / "fuera"
    cwd.mkdir()
    env = _toy_env(None)
    if mode == "import":
        command = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import check_deliverables_exist",
            str(motor / "scripts"),
        ]
    else:
        command = [
            sys.executable,
            str(motor / "scripts" / "check_deliverables_exist.py"),
            "--help",
        ]
    result = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0
    assert "NO MEDIBLE" not in result.stdout + result.stderr
    if mode == "help":
        assert "usage:" in result.stdout


def test_wot_010j_real_case_motor_deliverable_resolves_against_motor_root(tmp_path):
    """Regression: WOT-2026-010j blocked because a repo_motor FLT deliverable
    was resolved against --project-root (destino) instead of motor_root."""
    motor_root = tmp_path / "motor"
    destino_root = tmp_path / "destino"
    motor_root.mkdir()
    destino_root.mkdir()

    deliverable = motor_root / "docs" / "test_performance"
    deliverable.mkdir(parents=True)
    (deliverable / "test_performance_baseline_WOT-2026-010j.md").write_text(
        "report", encoding="utf-8"
    )

    plan = (
        "## Metadata\n"
        "- **delivery_authority:** repo_motor\n\n"
        "## Files Likely Touched\n\n"
        "### repo_motor\n"
        "- `docs/test_performance/test_performance_baseline_WOT-2026-010j.md`\n"
    )
    code, output = _run_with_plan(plan, destino_root, motor_root=motor_root)
    assert code == 0, output


def test_namespaced_repo_motor_deliverable_passes(tmp_path):
    motor_root = tmp_path / "motor"
    destino_root = tmp_path / "destino"
    motor_root.mkdir()
    destino_root.mkdir()
    (motor_root / "scripts").mkdir()
    (motor_root / "scripts" / "thing.py").write_text("x = 1\n", encoding="utf-8")

    plan = "## Files Likely Touched\n\n### repo_motor\n- `scripts/thing.py`\n"
    code, output = _run_with_plan(plan, destino_root, motor_root=motor_root)
    assert code == 0, output


def test_namespaced_repo_destino_deliverable_passes_no_regression(tmp_path):
    motor_root = tmp_path / "motor"
    destino_root = tmp_path / "destino"
    motor_root.mkdir()
    destino_root.mkdir()
    (destino_root / ".agent" / "collaboration").mkdir(parents=True)
    (destino_root / "execution_log.md").write_text("log", encoding="utf-8")

    plan = "## Files Likely Touched\n\n### repo_destino\n- `execution_log.md`\n"
    code, output = _run_with_plan(plan, destino_root, motor_root=motor_root)
    assert code == 0, output


def test_namespaced_repo_motor_missing_deliverable_fails_closed(tmp_path):
    motor_root = tmp_path / "motor"
    destino_root = tmp_path / "destino"
    motor_root.mkdir()
    destino_root.mkdir()

    plan = "## Files Likely Touched\n\n### repo_motor\n- `scripts/does_not_exist.py`\n"
    code, output = _run_with_plan(plan, destino_root, motor_root=motor_root)
    assert code == 1
    assert "does_not_exist.py" in output


def test_read_inspect_only_and_manager_only_not_treated_as_deliverables(tmp_path):
    destino_root = tmp_path / "destino"
    destino_root.mkdir()

    plan = (
        "## Files Likely Touched\n\n"
        "### repo_destino\n"
        "- `execution_log.md`\n\n"
        "## Read/inspect only\n\n"
        "- `does_not_exist_either.md`\n\n"
        "## Manager-only\n\n"
        "- `also_missing.md`\n"
    )
    (destino_root / ".agent" / "collaboration").mkdir(parents=True)
    (destino_root / "execution_log.md").write_text("log", encoding="utf-8")

    code, output = _run_with_plan(plan, destino_root, motor_root=destino_root)
    assert code == 0, output


def test_manager_only_flt_subheading_hyphenated_is_skipped(tmp_path):
    """WOT-2026-097a follow-up: '### Manager-only' (hyphen) INSIDE Files Likely
    Touched must be skipped exactly like '### Read/inspect only', per
    _extract_flt_paths's own docstring ("Read/inspect only and Manager-only
    sub-headings are skipped entirely"). _SKIP_SUBHEADER_MARKERS previously only
    listed "manager only" (space), which never matches "Manager-only" (hyphen,
    lower() does not insert spaces for hyphens) -- the contract the docstring
    promises was never actually enforced for this exact heading spelling.

    MUTATION: reverting _SKIP_SUBHEADER_MARKERS to omit "manager-only" makes
    this test fail (exit 1, missing file reported), because the path under
    the unmatched heading falls through to the default root as a real
    deliverable instead of being skipped.
    """
    destino_root = tmp_path / "destino"
    destino_root.mkdir()
    (destino_root / ".agent" / "collaboration").mkdir(parents=True)

    plan = (
        "## Files Likely Touched\n\n"
        "### repo_destino\n"
        "- `execution_log.md`\n\n"
        "### Manager-only\n"
        "- `missing_manager_gate.py`\n"
    )
    (destino_root / "execution_log.md").write_text("log", encoding="utf-8")

    code, output = _run_with_plan(plan, destino_root, motor_root=destino_root)
    assert code == 0, output
    assert "missing_manager_gate.py" not in output


def test_wot_016w_flt_bullet_with_trailing_annotation_resolves_and_checked(tmp_path):
    """Regression: WOT-2026-016w. A FLT bullet with a trailing descriptive
    annotation after the path (e.g. "scripts/x.py (nuevo, el gate)") must be
    resolved to the path and checked for existence on disk, not silently
    discarded just because the full bullet line contains a space. Using a
    missing deliverable here proves the resolver actually looked at the path:
    if the bullet were still discarded, the script would report code == 0
    (false-green) instead of catching the missing file."""
    motor_root = tmp_path / "motor"
    destino_root = tmp_path / "destino"
    motor_root.mkdir()
    destino_root.mkdir()

    plan = (
        "## Files Likely Touched\n\n"
        "### repo_motor\n"
        "- `scripts/annotated_thing.py` (nuevo, el gate)\n"
    )
    code, output = _run_with_plan(plan, destino_root, motor_root=motor_root)
    assert code == 1
    assert "annotated_thing.py" in output


def test_wot_016w_flt_bullet_with_trailing_annotation_passes_when_exists(tmp_path):
    """Companion to the regression above: the same annotated bullet resolves
    to scripts/annotated_thing.py (not to the full line with the annotation,
    which could never exist as a file) when that path is present on disk."""
    motor_root = tmp_path / "motor"
    destino_root = tmp_path / "destino"
    motor_root.mkdir()
    destino_root.mkdir()
    (motor_root / "scripts").mkdir()
    (motor_root / "scripts" / "annotated_thing.py").write_text(
        "x = 1\n", encoding="utf-8"
    )

    plan = (
        "## Files Likely Touched\n\n"
        "### repo_motor\n"
        "- `scripts/annotated_thing.py` (nuevo, el gate)\n"
    )
    code, output = _run_with_plan(plan, destino_root, motor_root=motor_root)
    assert code == 0, output


def test_wot_010j_real_case_narrative_note_not_treated_as_deliverable(tmp_path):
    """Regression: a narrative "Notas" bullet inside the FLT section that
    happens to mention backticked filenames in prose (real WOT-2026-010j
    work_plan.md content) must not be parsed as a declared deliverable just
    because it starts with "-" and contains backticks."""
    motor_root = tmp_path / "motor"
    destino_root = tmp_path / "destino"
    motor_root.mkdir()
    destino_root.mkdir()

    deliverable = motor_root / "docs" / "test_performance"
    deliverable.mkdir(parents=True)
    (deliverable / "test_performance_baseline_WOT-2026-010j.md").write_text(
        "report", encoding="utf-8"
    )
    (destino_root / ".agent" / "collaboration").mkdir(parents=True)
    (destino_root / ".agent" / "collaboration" / "work_plan.md").write_text(
        "placeholder", encoding="utf-8"
    )

    plan = (
        "## Files Likely Touched\n\n"
        "### repo_motor\n"
        "- `docs/test_performance/test_performance_baseline_WOT-2026-010j.md`\n\n"
        "### repo_destino\n"
        "- `.agent/collaboration/work_plan.md`\n\n"
        "Notas (no forman parte del FLT parseable):\n"
        "- Los scripts y tests inspeccionados (`scripts/run_pytest_safe.py`,\n"
        "  `scripts/run_gates_dispatch.py`) son **read/inspect only**.\n"
    )
    code, output = _run_with_plan(plan, destino_root, motor_root=motor_root)
    assert code == 0, output
