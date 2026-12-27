"""Pruebas de ejecucion en frio para scripts del motor.

Before: los scripts se lanzan desde un cwd ajeno, sin variables de entorno que
        amplien el import path.
During: las pruebas ejecutan la ruta absoluta productiva y cargan el catalogo
        como un script, sin invocar el bloque ``__main__`` del catalogo.
After: los cuatro entrypoints del ticket resuelven sus imports ``scripts.*``
       sin ``ModuleNotFoundError``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from scripts import check_cold_script_imports as cold


ROOT = Path(__file__).resolve().parents[2]
GUARD_SOURCE = ROOT / "scripts" / "check_cold_script_imports.py"


def _cold_environment() -> dict[str, str]:
    """Before: the inherited process environment may contain import-path knobs.
    During: remove every variable that can add or replace Python search paths.
    After: return an environment suitable for a production cold-start probe.
    """
    environment = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONSAFEPATH", "PYTHONHOME"):
        environment.pop(name, None)
    return environment


def _fixture_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """Before: receive source files relative to a temporary motor root.
    During: materialize them and copy the real guard into ``scripts/``.
    After: return an executable fixture that uses the production guard code.
    """
    for relative, content in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    guard = tmp_path / "scripts" / GUARD_SOURCE.name
    guard.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(GUARD_SOURCE, guard)
    return tmp_path


def _run_guard(repo: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Before: a fixture motor and CLI arguments are ready.
    During: invoke the copied guard from the fixture root with a clean environment.
    After: return the real subprocess result for assertions on output and rc.
    """
    return subprocess.run(
        [sys.executable, str(repo / "scripts" / GUARD_SOURCE.name), *arguments],
        cwd=repo,
        env=_cold_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _script_without_bootstrap() -> str:
    """Before: build a script with a cold module-level scripts import.
    During: keep a main guard but never call it from the cold probe.
    After: return the minimal source used by module-level failure fixtures.
    """
    return """from scripts.helper import VALUE

if __name__ == "__main__":
    raise SystemExit(VALUE)
"""


def _helper() -> str:
    """Before: a fixture import needs a concrete sibling module.
    During: expose one harmless value.
    After: return source for the helper module.
    """
    return "VALUE = 0\n"


def test_d4_scripts_start_from_external_cwd(tmp_path: Path) -> None:
    """Before: D4 entrypoints are run by absolute path from a foreign cwd.
    During: invoke each documented help path with a clean import environment.
    After: every entrypoint exits successfully without an import failure.
    """
    scripts = (
        ROOT / "scripts" / "batch_destination_controller.py",
        ROOT / "scripts" / "flight" / "migrate_archive_index.py",
    )

    for script in scripts:
        result = subprocess.run(
            [sys.executable, str(script), "--help"],
            cwd=tmp_path,
            env=_cold_environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert result.returncode == 0, f"{script}: {result.stderr}"
        assert "ModuleNotFoundError" not in result.stderr


def test_catalog_loads_as_script_from_external_cwd(tmp_path: Path) -> None:
    """Before: the catalog loader is imported by absolute file path.
    During: reproduce script execution with ``scripts/`` as ``sys.path[0]`` and
        call only the deferred loader function.
    After: the loader resolves the motor package without ModuleNotFoundError.
    """
    script = ROOT / "scripts" / "check_ensemble_profile_catalog.py"
    guard_result = _run_guard(ROOT, "--staged", str(script))
    assert guard_result.returncode == 0, guard_result.stdout + guard_result.stderr
    probe = """
import importlib.util
import sys

script = sys.argv[1]
sys.path[0] = script.rsplit('\\\\', 1)[0].rsplit('/', 1)[0]
spec = importlib.util.spec_from_file_location('catalog_script', script)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.load_motor_config()
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(script)],
        cwd=tmp_path,
        env=_cold_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "ModuleNotFoundError" not in result.stderr


def test_m01_module_import_reports_module_broken_and_bootstrap_controls(
    tmp_path: Path,
) -> None:
    """Before: a module-level scripts import has no cold-start bootstrap.
    During: compare the real guard with a control that inserts the motor root.
    After: the defect is one MODULO_ROTO and the control is clean.
    """
    files = {
        "scripts/a.py": _script_without_bootstrap(),
        "scripts/helper.py": _helper(),
    }
    repo = _fixture_repo(tmp_path / "broken", files)
    broken = _run_guard(repo, "--staged", "scripts/a.py")
    assert broken.returncode == 1
    assert broken.stdout.count("MODULO_ROTO") == 1
    assert "NO_RESUELVE" not in broken.stdout

    files["scripts/a.py"] = (
        "import sys\n"
        "from pathlib import Path\n\n"
        "_ROOT = Path(__file__).resolve().parents[1]\n"
        "if str(_ROOT) not in sys.path:\n"
        "    sys.path.insert(0, str(_ROOT))\n\n"
        "from scripts.helper import VALUE  # noqa: E402\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(VALUE)\n"
    )
    control = _fixture_repo(tmp_path / "control", files)
    result = _run_guard(control, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_m02_deferred_import_is_checked_without_running_main(tmp_path: Path) -> None:
    """Before: a function contains a scripts import but main is never called.
    During: compare the cold guard with a same-function R3f bootstrap control.
    After: the first case is NO_RESUELVE and the control has no finding.
    """
    source = """import argparse

def main():
    parser = argparse.ArgumentParser()
    parser.parse_args()
    from scripts.helper import VALUE
    return VALUE

if __name__ == "__main__":
    main()
"""
    repo = _fixture_repo(
        tmp_path / "broken",
        {"scripts/a.py": source, "scripts/helper.py": _helper()},
    )
    cold = _run_guard(repo, "--staged", "scripts/a.py")
    assert cold.returncode == 1
    assert cold.stdout.count("NO_RESUELVE") == 1
    actual = subprocess.run(
        [sys.executable, str(repo / "scripts/a.py"), "--help"],
        cwd=tmp_path,
        env=_cold_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert actual.returncode == 0, actual.stderr

    control_source = source.replace(
        "    from scripts.helper import VALUE\n",
        "    import sys\n"
        "    from pathlib import Path\n"
        "    _root = Path(__file__).resolve().parents[1]\n"
        "    sys.path.insert(0, str(_root))\n"
        "    from scripts.helper import VALUE\n",
    )
    control = _fixture_repo(
        tmp_path / "control",
        {"scripts/a.py": control_source, "scripts/helper.py": _helper()},
    )
    result = _run_guard(control, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_m03_type_checking_import_is_excluded(tmp_path: Path) -> None:
    """Before: the only scripts import is under TYPE_CHECKING.
    During: scan the real fixture without executing the main block.
    After: the type-only import produces no finding.
    """
    source = """from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scripts.missing import VALUE

if __name__ == "__main__":
    raise SystemExit(0)
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_m04_importerror_try_is_excluded(tmp_path: Path) -> None:
    """Before: a scripts import is guarded by an ImportError handler.
    During: let the module body execute its real fallback path.
    After: the guarded import is not reported.
    """
    source = """try:
    from scripts.missing import VALUE
except ImportError:
    VALUE = 0

if __name__ == "__main__":
    raise SystemExit(VALUE)
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_m05_dual_import_requires_existing_sibling(tmp_path: Path) -> None:
    """Before: the dual import form has a bare sibling fallback.
    During: run once with the sibling and once without it.
    After: the existing-sibling form is excluded; the missing-sibling form fails.
    """
    source = """try:
    from helper import VALUE
except ImportError:
    from scripts.helper import VALUE

if __name__ == "__main__":
    raise SystemExit(VALUE)
"""
    existing = _fixture_repo(
        tmp_path / "existing",
        {"scripts/a.py": source, "scripts/helper.py": _helper()},
    )
    result = _run_guard(existing, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr

    missing = _fixture_repo(tmp_path / "missing", {"scripts/a.py": source})
    result = _run_guard(missing, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert "MODULO_ROTO" in result.stdout


def test_m06_transitive_sibling_bootstrap_resolves_import(tmp_path: Path) -> None:
    """Before: a bare sibling inserts the motor root during module execution.
    During: load the sibling before resolving the following scripts import.
    After: the transitive bootstrap is observed by the cold subprocess.
    """
    bootstrap = """import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
"""
    source = """import bootstrap_helper
from scripts.helper import VALUE

if __name__ == "__main__":
    raise SystemExit(VALUE)
"""
    repo = _fixture_repo(
        tmp_path,
        {
            "scripts/a.py": source,
            "scripts/bootstrap_helper.py": bootstrap,
            "scripts/helper.py": _helper(),
        },
    )
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_m07_main_block_is_never_executed(tmp_path: Path) -> None:
    """Before: the script main block writes a sentinel if it runs.
    During: the cold probe uses a non-main runpy name.
    After: the sentinel is absent after the guard completes.
    """
    sentinel = tmp_path / "scripts" / "sentinel.txt"
    source = f"""from pathlib import Path

if __name__ == "__main__":
    Path(r"{sentinel}").write_text("executed", encoding="utf-8")
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not sentinel.exists()


def test_m13_debt_suppresses_live_finding_and_rejects_stale_debt(
    tmp_path: Path,
) -> None:
    """Before: a fixture can be either broken or repaired under one debt row.
    During: inject the debt table through the test-only CLI option.
    After: live debt suppresses the finding and repaired debt is STALE.
    """
    repo = _fixture_repo(
        tmp_path / "broken",
        {"scripts/a.py": _script_without_bootstrap(), "scripts/helper.py": _helper()},
    )
    debt = repo / "debt.json"
    debt.write_text(
        json.dumps(
            [
                {
                    "script": "scripts/a.py",
                    "module": "scripts.helper",
                    "kind": "MODULO_ROTO",
                    "owner": "WOT-2026-239m",
                }
            ]
        ),
        encoding="utf-8",
    )
    result = _run_guard(repo, "--staged", "scripts/a.py", "--debt-file", str(debt))
    assert result.returncode == 0
    assert "suprim" in result.stdout.lower()

    repaired = _fixture_repo(
        tmp_path / "repaired",
        {
            "scripts/a.py": (
                "import sys\nfrom pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
                "from scripts.helper import VALUE  # noqa: E402\n"
                'if __name__ == "__main__":\n    raise SystemExit(VALUE)\n'
            ),
            "scripts/helper.py": _helper(),
        },
    )
    repaired_debt = repaired / "debt.json"
    repaired_debt.write_text(debt.read_text(encoding="utf-8"), encoding="utf-8")
    result = _run_guard(
        repaired,
        "--staged",
        "scripts/a.py",
        "--debt-file",
        str(repaired_debt),
    )
    assert result.returncode == 1
    assert "STALE" in result.stdout


def test_m18_staged_empty_is_explicit_skip_and_tree_mode_scans(tmp_path: Path) -> None:
    """Before: a fixture tree contains a broken staged candidate.
    During: exercise empty staged, selected staged, and full-tree modes.
    After: empty staged skips explicitly; both analysis modes report failure.
    """
    repo = _fixture_repo(
        tmp_path,
        {"scripts/a.py": _script_without_bootstrap(), "scripts/helper.py": _helper()},
    )
    skipped = _run_guard(repo, "--staged")
    assert skipped.returncode == 0
    assert "SKIP EXPLICITO" in skipped.stdout
    assert "N=0" in skipped.stdout

    staged = _run_guard(repo, "--staged", "scripts/a.py")
    assert staged.returncode == 1
    complete = _run_guard(repo)
    assert complete.returncode == 1
    assert "MODULO_ROTO" in complete.stdout


def test_m19_non_root_static_path_is_fail_closed(tmp_path: Path) -> None:
    """Before: a same-function insertion points outside the motor root.
    During: compare it with the actual root expression control.
    After: the foreign insertion remains NO_RESUELVE; the root resolves.
    """
    source = """import sys
from pathlib import Path

def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "other"))
    from scripts.helper import VALUE
    return VALUE

if __name__ == "__main__":
    main()
"""
    files = {"scripts/a.py": source, "scripts/helper.py": _helper()}
    repo = _fixture_repo(tmp_path / "foreign", files)
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert "NO_RESUELVE" in result.stdout

    control = source.replace('parents[1] / "other"', "parents[1]")
    repo = _fixture_repo(tmp_path / "root", {**files, "scripts/a.py": control})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_m20_same_module_bootstrap_helper_is_required_for_r3g(tmp_path: Path) -> None:
    """Before: a function calls a local helper before its deferred import.
    During: compare helper bodies with and without sys.path mutation.
    After: only the helper containing insertion is excluded by R3g.
    """
    source = """import sys

def _boot(root):
    sys.path.insert(0, root)

def main():
    _boot("not evaluated")
    from scripts.helper import VALUE
    return VALUE

if __name__ == "__main__":
    main()
"""
    repo = _fixture_repo(
        tmp_path / "with_helper",
        {"scripts/a.py": source, "scripts/helper.py": _helper()},
    )
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr

    without = source.replace("    sys.path.insert(0, root)\n", "    pass\n")
    repo = _fixture_repo(
        tmp_path / "without_helper",
        {"scripts/a.py": without, "scripts/helper.py": _helper()},
    )
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert "NO_RESUELVE" in result.stdout


def test_module_failure_short_circuits_function_find_spec(tmp_path: Path) -> None:
    """Before: module execution raises and a function also imports scripts.*.
    During: process the module body and apply the D2 short circuit.
    After: exactly one MODULO_ROTO is reported and no NO_RESUELVE cascades.
    """
    source = """from scripts.missing_module import VALUE

def deferred():
    from scripts.other_missing import VALUE

if __name__ == "__main__":
    deferred()
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("MODULO_ROTO") == 1
    assert "NO_RESUELVE" not in result.stdout


def test_143i_m01_bare_agent_module_import_and_bootstrap_control(
    tmp_path: Path,
) -> None:
    """Before: a module-level bare import targets ``.agent`` in cold mode.
    During: compare the guard and an explicit ``.agent`` bootstrap.
    After: the unbootstrapped script is broken and the control is clean.
    """
    source = (
        'from agent_mod import VALUE\n\nif __name__ == "__main__":\n    print(VALUE)\n'
    )
    broken = _fixture_repo(
        tmp_path / "broken",
        {"scripts/solo_bare.py": source, ".agent/agent_mod.py": "VALUE = 1\n"},
    )
    result = _run_guard(broken, "--staged", "scripts/solo_bare.py")
    assert result.returncode == 1
    assert result.stdout.count("MODULO_ROTO") == 1
    actual = subprocess.run(
        [sys.executable, str(broken / "scripts/solo_bare.py"), "--help"],
        cwd=tmp_path,
        env=_cold_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert actual.returncode == 1

    control_source = (
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.agent'))\n"
        "from agent_mod import VALUE\n"
        'if __name__ == "__main__":\n    print(VALUE)\n'
    )
    control = _fixture_repo(
        tmp_path / "control",
        {
            "scripts/solo_bare.py": control_source,
            ".agent/agent_mod.py": "VALUE = 1\n",
        },
    )
    result = _run_guard(control, "--staged", "scripts/solo_bare.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_143i_m02_deferred_agent_import_uses_same_function_bootstrap(
    tmp_path: Path,
) -> None:
    """Before: a deferred ``.agent`` import lacks a bootstrap.
    During: verify cold execution and the ``/`` path control.
    After: only the unbootstrapped case reports ``NO_RESUELVE``.
    """
    source = """import argparse

def load():
    argparse.ArgumentParser().parse_args()
    from agent_mod import VALUE
    return VALUE

if __name__ == "__main__":
    load()
"""
    files = {"scripts/a.py": source, ".agent/agent_mod.py": "VALUE = 1\n"}
    broken = _fixture_repo(tmp_path / "broken", files)
    result = _run_guard(broken, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("NO_RESUELVE") == 1
    actual = subprocess.run(
        [sys.executable, str(broken / "scripts/a.py"), "--help"],
        cwd=tmp_path,
        env=_cold_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert actual.returncode == 0

    control_source = source.replace(
        "    from agent_mod import VALUE\n",
        "    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.agent'))\n"
        "    from agent_mod import VALUE\n",
    ).replace(
        "import argparse\n", "import argparse\nimport sys\nfrom pathlib import Path\n"
    )
    control = _fixture_repo(
        tmp_path / "control",
        {"scripts/a.py": control_source, ".agent/agent_mod.py": "VALUE = 1\n"},
    )
    result = _run_guard(control, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_143i_m03_root_bootstrap_does_not_resolve_agent_module(
    tmp_path: Path,
) -> None:
    """Before: an evaluable root insertion is not the module directory.
    During: compare root and ``.agent`` insertion controls.
    After: root reports ``NO_RESUELVE`` and ``.agent`` is accepted.
    """
    template = """import sys
from pathlib import Path

def load():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / INSERTION))
    from agent_mod import VALUE
    return VALUE

if __name__ == "__main__":
    load()
"""
    files = {
        "scripts/a.py": template.replace("INSERTION", '""'),
        ".agent/agent_mod.py": "VALUE = 1\n",
    }
    broken = _fixture_repo(tmp_path / "broken", files)
    result = _run_guard(broken, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("NO_RESUELVE") == 1
    control = _fixture_repo(
        tmp_path / "control",
        {**files, "scripts/a.py": template.replace("INSERTION", '".agent"')},
    )
    result = _run_guard(control, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_143i_m04_non_evaluable_agent_bootstrap_is_accepted(tmp_path: Path) -> None:
    """Before: a function derives the bootstrap path from its parameter.
    During: inspect the deferred import without evaluating that parameter.
    After: the local non-evaluable insertion excludes the finding.
    """
    source = """import sys

def load(root):
    sys.path.insert(0, str(root / ".agent"))
    from agent_mod import VALUE
    return VALUE

if __name__ == "__main__":
    load(None)
"""
    repo = _fixture_repo(
        tmp_path,
        {"scripts/a.py": source, ".agent/agent_mod.py": "VALUE = 1\n"},
    )
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_143i_m05_sibling_bare_import_is_excluded_but_agent_is_not(
    tmp_path: Path,
) -> None:
    """Before: sibling imports are resolved by the script directory.
    During: move the same module to ``.agent`` without adding a bootstrap.
    After: only the moved module is reported.
    """
    source = 'from sibling_mod import VALUE\n\nif __name__ == "__main__":\n    print(VALUE)\n'
    sibling = _fixture_repo(
        tmp_path / "sibling",
        {"scripts/a.py": source, "scripts/sibling_mod.py": "VALUE = 1\n"},
    )
    result = _run_guard(sibling, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr
    moved = _fixture_repo(
        tmp_path / "agent",
        {"scripts/a.py": source, ".agent/sibling_mod.py": "VALUE = 1\n"},
    )
    result = _run_guard(moved, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("MODULO_ROTO") == 1


def test_143i_m06_stdlib_and_absent_third_party_are_ignored(tmp_path: Path) -> None:
    """Before: stdlib and absent third-party names are not motor modules.
    During: create the absent name only in the control fixture.
    After: the baseline is clean and the motor module is reported.
    """
    source = """import json

def load():
    import modulo_inexistente_tr170
    return modulo_inexistente_tr170.VALUE

if __name__ == "__main__":
    print(json.dumps({}))
"""
    baseline = _fixture_repo(tmp_path / "baseline", {"scripts/a.py": source})
    result = _run_guard(baseline, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr
    control = _fixture_repo(
        tmp_path / "control",
        {
            "scripts/a.py": source,
            ".agent/modulo_inexistente_tr170.py": "VALUE = 1\n",
        },
    )
    result = _run_guard(control, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("NO_RESUELVE") == 1


def test_143i_m07_real_tree_publishes_motor_site_count() -> None:
    """Before: the real motor tree is the production denominator.
    During: run the guard in full-tree mode and parse both site classes.
    After: the tree is clean and the D1 site count is positive.
    """
    result = _run_guard(ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "hallazgos=0" in result.stdout
    line = next(
        line for line in result.stdout.splitlines() if "sitios scripts=" in line
    )
    parts = dict(item.split("=") for item in line.split()[-2:])
    assert int(parts["motor"]) > 0


def test_143i_m12_root_package_precedes_agent_package(tmp_path: Path) -> None:
    """Before: a package exists in both root locations.
    During: compare ``.agent`` and root insertion before the import.
    After: root precedence makes only the root insertion a valid bootstrap.
    """
    template = """import sys
from pathlib import Path

def load():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / LOCATION))
    import pkgx
    return pkgx.VALUE

if __name__ == "__main__":
    load()
"""
    files = {
        "scripts/a.py": template.replace("LOCATION", '".agent"'),
        "pkgx/__init__.py": "VALUE = 1\n",
        ".agent/pkgx/__init__.py": "VALUE = 2\n",
    }
    agent = _fixture_repo(tmp_path / "agent", files)
    result = _run_guard(agent, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("NO_RESUELVE") == 1
    root = _fixture_repo(
        tmp_path / "root",
        {**files, "scripts/a.py": template.replace("LOCATION", '""')},
    )
    result = _run_guard(root, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_143i_m13_division_path_is_fail_closed_for_foreign_directory(
    tmp_path: Path,
) -> None:
    """Before: static ``/`` paths distinguish foreign and ``.agent`` targets.
    During: run both fixtures with the same deferred motor import.
    After: the foreign path reports and the module directory path excludes it.
    """
    template = """import sys
from pathlib import Path

def load():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / LOCATION))
    from agent_mod import VALUE
    return VALUE

if __name__ == "__main__":
    load()
"""
    foreign = _fixture_repo(
        tmp_path / "foreign",
        {
            "scripts/a.py": template.replace("LOCATION", '"otro"'),
            ".agent/agent_mod.py": "VALUE = 1\n",
        },
    )
    result = _run_guard(foreign, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("NO_RESUELVE") == 1
    agent = _fixture_repo(
        tmp_path / "agent",
        {
            "scripts/a.py": template.replace("LOCATION", '".agent"'),
            ".agent/agent_mod.py": "VALUE = 1\n",
        },
    )
    result = _run_guard(agent, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def test_143i_m13b_alias_division_path_is_fail_closed(tmp_path: Path) -> None:
    """Before: a local alias can carry a statically evaluable division path.
    During: compare a foreign alias target with the module directory target.
    After: only the foreign alias reports ``NO_RESUELVE``.
    """
    template = """import sys
from pathlib import Path

def load():
    p = Path(__file__).resolve().parents[1] / LOCATION
    sys.path.insert(0, str(p))
    from agent_mod import VALUE
    return VALUE

if __name__ == "__main__":
    load()
"""
    foreign = _fixture_repo(
        tmp_path / "foreign",
        {
            "scripts/a.py": template.replace("LOCATION", '"otro"'),
            ".agent/agent_mod.py": "VALUE = 1\n",
        },
    )
    result = _run_guard(foreign, "--staged", "scripts/a.py")
    assert result.returncode == 1
    assert result.stdout.count("NO_RESUELVE") == 1
    agent = _fixture_repo(
        tmp_path / "agent",
        {
            "scripts/a.py": template.replace("LOCATION", '".agent"'),
            ".agent/agent_mod.py": "VALUE = 1\n",
        },
    )
    result = _run_guard(agent, "--staged", "scripts/a.py")
    assert result.returncode == 0, result.stdout + result.stderr


def _parallel_fixture_repo(tmp_path: Path, count: int, *, clean: bool = False) -> Path:
    """Before: receive a temporary root for the concurrency probes.
    During: create only numbered scripts, without copying the guard itself.
    After: return a fixture whose scripts can be passed to the real module.
    """
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    for index in range(count):
        name = f"g{index:02d}"
        if clean:
            source = 'import json\n\nif __name__ == "__main__":\n    pass\n'
        elif index % 2 == 0:
            source = (
                f'import scripts.x{index:02d}\n\nif __name__ == "__main__":\n    pass\n'
            )
        else:
            source = (
                "def load():\n"
                f"    import scripts.x{index:02d}\n\n"
                'if __name__ == "__main__":\n    pass\n'
            )
        (scripts / f"{name}.py").write_text(source, encoding="utf-8")
    return tmp_path


def _parallel_probe(
    script: Path, function_modules: list[str]
) -> tuple[str | None, dict[str, str]]:
    """Before: receive one numbered fixture script.
    During: finish the last script first inside each group of four, so arrival
        order is the reverse, then return deterministic findings.
    After: expose the probe result expected by the concurrency tests.
    """
    index = int(script.stem[1:])
    time.sleep(0.03 * (3 - index % 4))
    if index % 2 == 0:
        return f"RuntimeError: probe g{index:02d}", {}
    return None, {module: f"missing g{index:02d}" for module in function_modules}


def _capture_parallel_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    workers: int | None,
    *,
    debt_file: Path | None = None,
) -> tuple[int, str, str]:
    """Before: receive a fixture and the requested worker count.
    During: patch only the cold probe and execute the real guard main function.
    After: return rc and complete captured stdout/stderr.
    """
    monkeypatch.setattr(cold, "_cold_probe", _parallel_probe)
    arguments = ["--motor-root", str(repo)]
    if debt_file is not None:
        arguments.extend(["--debt-file", str(debt_file)])
    with monkeypatch.context() as patch:
        if workers is not None:
            patch.setattr(cold, "_WORKERS", workers, raising=False)
        result = cold.main(arguments)
        captured = capsys.readouterr()
    return result, captured.out, captured.err


def _spy_executor(calls: list[int]) -> type:
    """Before: receive a call log for executor construction.
    During: wrap the real executor while recording its worker count.
    After: return a context manager compatible with production execution.
    """

    class SpyExecutor:
        def __init__(self, *, max_workers: int) -> None:
            calls.append(max_workers)
            self._executor = ThreadPoolExecutor(max_workers=max_workers)

        def __enter__(self) -> SpyExecutor:
            self._executor.__enter__()
            return self

        def __exit__(self, *args: object) -> None:
            self._executor.__exit__(*args)

        def map(self, *args: object, **kwargs: object) -> object:
            return self._executor.map(*args, **kwargs)

    return SpyExecutor


def test_143k_i01_parallel_output_matches_serial_and_is_ordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-01. Before: twelve alternating fixture scripts have both finding classes.
    During: finish probes in reverse order and compare four workers with one.
    After: rc and complete streams match the hand-written ordered output.
    """
    repo = _parallel_fixture_repo(tmp_path, 12)
    parallel = _capture_parallel_run(monkeypatch, capsys, repo, None)
    serial = _capture_parallel_run(monkeypatch, capsys, repo, 1)
    expected = "".join(
        (
            f"[check-cold] MODULO_ROTO scripts/g{index:02d}.py:1 "
            f"scripts.x{index:02d} RuntimeError: probe g{index:02d}\n"
            if index % 2 == 0
            else f"[check-cold] NO_RESUELVE scripts/g{index:02d}.py:2 "
            f"scripts.x{index:02d} missing g{index:02d}\n"
        )
        for index in range(12)
    )
    expected += (
        "[check-cold] sitios scripts=12 motor=0\n[check-cold] N=12 hallazgos=12\n"
    )
    assert parallel == serial == (1, expected, "")


def test_143k_i01_debt_keeps_order_and_reports_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-01. Before: several findings are declared as debt in a shuffled file.
    During: run four workers and suppress live rows in script order.
    After: suppression, stale debt, findings, counts, and rc are exact.
    """
    repo = _parallel_fixture_repo(tmp_path, 12)
    debt = repo / "debt.json"
    debt.write_text(
        json.dumps(
            [
                {
                    "script": "scripts/g05.py",
                    "module": "scripts.x05",
                    "kind": "NO_RESUELVE",
                    "owner": "owner-05",
                },
                {
                    "script": "scripts/g00.py",
                    "module": "scripts.x00",
                    "kind": "MODULO_ROTO",
                    "owner": "owner-00",
                },
                {
                    "script": "scripts/g11.py",
                    "module": "scripts.x11",
                    "kind": "NO_RESUELVE",
                    "owner": "owner-11",
                },
                {
                    "script": "scripts/old.py",
                    "module": "scripts.x99",
                    "kind": "MODULO_ROTO",
                    "owner": "owner-old",
                },
            ]
        ),
        encoding="utf-8",
    )
    parallel = _capture_parallel_run(monkeypatch, capsys, repo, None, debt_file=debt)
    expected = (
        "[check-cold] DEUDA suprimida scripts/g00.py:1 scripts.x00 owner=owner-00\n"
        "[check-cold] DEUDA suprimida scripts/g05.py:2 scripts.x05 owner=owner-05\n"
        "[check-cold] DEUDA suprimida scripts/g11.py:2 scripts.x11 owner=owner-11\n"
        "[check-cold] STALE deuda scripts/old.py scripts.x99 owner=owner-old\n"
    )
    for index in (1, 2, 3, 4, 6, 7, 8, 9, 10):
        if index % 2 == 0:
            expected += f"[check-cold] MODULO_ROTO scripts/g{index:02d}.py:1 scripts.x{index:02d} RuntimeError: probe g{index:02d}\n"
        else:
            expected += f"[check-cold] NO_RESUELVE scripts/g{index:02d}.py:2 scripts.x{index:02d} missing g{index:02d}\n"
    expected += (
        "[check-cold] sitios scripts=12 motor=0\n[check-cold] N=12 hallazgos=10\n"
    )
    serial = _capture_parallel_run(monkeypatch, capsys, repo, 1, debt_file=debt)
    assert parallel == serial == (1, expected, "")


def test_143k_i02_last_script_is_counted_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-02. Before: the last of twelve scripts has a cold-import finding.
    During: analyze the complete tree with four workers.
    After: exact site and finding counts include g11.
    """
    repo = _parallel_fixture_repo(tmp_path, 12)
    result, stdout, stderr = _capture_parallel_run(monkeypatch, capsys, repo, None)
    assert result == 1
    assert stderr == ""
    assert "[check-cold] sitios scripts=12 motor=0\n" in stdout
    assert "[check-cold] N=12 hallazgos=12\n" in stdout
    assert (
        "[check-cold] NO_RESUELVE scripts/g11.py:2 scripts.x11 missing g11\n" in stdout
    )


def test_143k_i03_runtime_error_from_probe_is_not_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-03. Before: six clean scripts complete with a healthy probe.
    During: make a middle probe raise RuntimeError in a four-worker run.
    After: the healthy run is zero and the broken run raises the exception.
    """
    repo = _parallel_fixture_repo(tmp_path, 6, clean=True)
    monkeypatch.setattr(cold, "_cold_probe", lambda script, modules: (None, {}))
    assert cold.main(["--motor-root", str(repo)]) == 0
    capsys.readouterr()

    def broken(script: Path, modules: list[str]) -> tuple[str | None, dict[str, str]]:
        if script.stem == "g02":
            raise RuntimeError("probe exploded")
        return None, {}

    monkeypatch.setattr(cold, "_cold_probe", broken)
    with pytest.raises(RuntimeError, match="probe exploded"):
        cold.main(["--motor-root", str(repo)])


def test_143k_i03_value_error_returns_error_without_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-03. Before: a selected probe raises ValueError.
    During: execute it through the real main try/except boundary.
    After: rc, stderr, and absence of the N line match the contract.
    """
    repo = _parallel_fixture_repo(tmp_path, 6, clean=True)

    def broken(script: Path, modules: list[str]) -> tuple[str | None, dict[str, str]]:
        if script.stem == "g02":
            raise ValueError("sonda rota")
        return None, {}

    monkeypatch.setattr(cold, "_cold_probe", broken)
    result = cold.main(["--motor-root", str(repo)])
    captured = capsys.readouterr()
    assert result == 1
    assert captured.err == "[check-cold] ERROR: sonda rota\n"
    assert "N=" not in captured.out


def test_143k_i04_four_probes_run_together_and_no_fifth_enters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-04. Before: eight clean scripts can synchronize in groups of four.
    During: count active probes under a lock and use a timed barrier.
    After: the barrier is sound and the exact maximum concurrency is four.
    """
    repo = _parallel_fixture_repo(tmp_path, 8, clean=True)
    lock = threading.Lock()
    barrier = threading.Barrier(4)
    fifth = threading.Event()
    broken_barriers: list[str] = []
    active = 0
    maximum = 0

    def probe(script: Path, modules: list[str]) -> tuple[str | None, dict[str, str]]:
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active >= 5:
                fifth.set()
        try:
            try:
                barrier.wait(timeout=300)
            except threading.BrokenBarrierError:
                broken_barriers.append(script.name)
            fifth.wait(timeout=0.3)
            return None, {}
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(cold, "_cold_probe", probe)
    assert cold.main(["--motor-root", str(repo)]) == 0
    capsys.readouterr()
    assert broken_barriers == []
    assert maximum == 4


def test_143k_i05_single_staged_script_does_not_create_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-05. Before: one staged clean script is selected.
    During: spy on executor construction while running main directly.
    After: the single-script path has no executor calls and returns zero.
    """
    repo = _parallel_fixture_repo(tmp_path, 1, clean=True)
    calls: list[int] = []
    monkeypatch.setattr(cold, "ThreadPoolExecutor", _spy_executor(calls), raising=False)
    monkeypatch.setattr(cold, "_cold_probe", lambda script, modules: (None, {}))
    result = cold.main(["--motor-root", str(repo), "--staged", "scripts/g00.py"])
    captured = capsys.readouterr()
    assert result == 0
    assert "N=1" in captured.out
    assert calls == []


def test_143k_i04b_two_scripts_create_one_four_worker_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-04. Before: two staged clean scripts are selected.
    During: spy on the production executor and delegate to its implementation.
    After: exactly one executor is created with four workers.
    """
    repo = _parallel_fixture_repo(tmp_path, 2, clean=True)
    calls: list[int] = []
    monkeypatch.setattr(cold, "ThreadPoolExecutor", _spy_executor(calls), raising=False)
    monkeypatch.setattr(cold, "_cold_probe", lambda script, modules: (None, {}))
    result = cold.main(["--motor-root", str(repo)])
    captured = capsys.readouterr()
    assert result == 0
    assert "N=2" in captured.out
    assert calls == [4]


def test_143k_i05b_empty_scripts_tree_does_not_create_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """i-05. Before: the selected motor root has an empty scripts directory.
    During: run tree mode with an executor spy and no candidate scripts.
    After: the empty denominator is clean and no executor is constructed.
    """
    (tmp_path / "scripts").mkdir()
    calls: list[int] = []
    monkeypatch.setattr(cold, "ThreadPoolExecutor", _spy_executor(calls), raising=False)
    result = cold.main(["--motor-root", str(tmp_path)])
    captured = capsys.readouterr()
    assert result == 0
    assert (
        captured.out
        == "[check-cold] sitios scripts=0 motor=0\n[check-cold] N=0 hallazgos=0\n"
    )
    assert captured.err == ""
    assert calls == []


def test_143m_f01_load_error_reports_each_deferred_import(tmp_path: Path) -> None:
    """Before: a script fails during loading and has two deferred imports.
    During: run the cold guard against the fixture and derive source line numbers.
    After: both deferred imports are reported as module-load failures.
    """
    source = """raise RuntimeError("roto")

def first():
    import scripts.no_a

def second():
    import scripts.no_b

if __name__ == "__main__":
    pass
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    lines = [line for line in result.stdout.splitlines() if "MODULO_ROTO" in line]
    line_a = source.splitlines().index("    import scripts.no_a") + 1
    line_b = source.splitlines().index("    import scripts.no_b") + 1
    assert result.returncode == 1, (
        f"f-01: rc={result.returncode} salida={result.stdout}"
    )
    assert len(lines) == 2, f"f-01: filas={lines} salida={result.stdout}"
    assert f"scripts/a.py:{line_a} scripts.no_a" in lines[0] and "roto" in lines[0], (
        f"f-01: linea_a={line_a} filas={lines}"
    )
    assert f"scripts/a.py:{line_b} scripts.no_b" in lines[1] and "roto" in lines[1], (
        f"f-01: linea_b={line_b} filas={lines}"
    )


def test_143m_f02_timeout_reports_deferred_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: a script has one deferred import and its cold probe times out.
    During: replace subprocess.run inside the production module and call main.
    After: the timeout is reported as one MODULO_ROTO finding.
    """
    source = """def load():
    import scripts.no_a

if __name__ == "__main__":
    pass
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})

    def timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="cold-probe", timeout=60)

    monkeypatch.setattr(cold.subprocess, "run", timeout)
    result = cold.main(["--motor-root", str(repo), "--staged", "scripts/a.py"])
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if "MODULO_ROTO" in line]
    line_a = source.splitlines().index("    import scripts.no_a") + 1
    assert result == 1, f"f-02: rc={result} salida={captured.out}"
    assert len(lines) == 1, f"f-02: filas={lines} salida={captured.out}"
    assert (
        f"scripts/a.py:{line_a} scripts.no_a" in lines[0]
        and "TimeoutExpired" in lines[0]
    ), f"f-02: linea={line_a} filas={lines}"


def test_143m_f03_module_import_wins_over_deferred(tmp_path: Path) -> None:
    """Before: a load error coexists with one module and two deferred imports.
    During: analyze the fixture through the real subprocess guard.
    After: only the module-level import is reported and no deferred cascade leaks.
    """
    source = """import scripts.no_m

raise RuntimeError("roto")

def first():
    import scripts.no_a

def second():
    import scripts.no_b

if __name__ == "__main__":
    pass
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    lines = [
        line
        for line in result.stdout.splitlines()
        if "MODULO_ROTO" in line or "NO_RESUELVE" in line
    ]
    line_m = source.splitlines().index("import scripts.no_m") + 1
    assert result.returncode == 1, (
        f"f-03: rc={result.returncode} salida={result.stdout}"
    )
    assert len(lines) == 1, f"f-03: hallazgos={lines} salida={result.stdout}"
    assert "MODULO_ROTO" in lines[0], f"f-03: fila={lines[0]}"
    assert f"scripts/a.py:{line_m} scripts.no_m" in lines[0], (
        f"f-03: linea={line_m} fila={lines[0]}"
    )
    assert "NO_RESUELVE" not in result.stdout, f"f-03: salida={result.stdout}"
    assert "scripts.no_a" not in lines[0], f"f-03: fila={lines[0]}"
    assert "scripts.no_b" not in lines[0], f"f-03: fila={lines[0]}"


def test_143m_f04_load_error_without_watched_imports_is_silent(tmp_path: Path) -> None:
    """Before: a script raises while loading but has no watched imports.
    During: run the production guard on the minimal fixture.
    After: the load error remains silent with zero findings.
    """
    source = """raise RuntimeError("roto")

if __name__ == "__main__":
    pass
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, (
        f"f-04: rc={result.returncode} salida={result.stdout}"
    )
    assert "hallazgos=0" in result.stdout, f"f-04: salida={result.stdout}"
    assert "MODULO_ROTO" not in result.stdout, f"f-04: salida={result.stdout}"


def test_143m_f04_bootstrapped_deferred_import_is_silent(tmp_path: Path) -> None:
    """Before: a failing script bootstraps the motor root before its deferred import.
    During: scan the prepared fixture through the production guard.
    After: the bootstrapped import is excluded and no finding is emitted.
    """
    source = """raise RuntimeError("roto")

def load():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import scripts.no_a

if __name__ == "__main__":
    pass
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    result = _run_guard(repo, "--staged", "scripts/a.py")
    assert result.returncode == 0, (
        f"f-04: rc={result.returncode} salida={result.stdout}"
    )
    assert "hallazgos=0" in result.stdout, f"f-04: salida={result.stdout}"
    assert "MODULO_ROTO" not in result.stdout, f"f-04: salida={result.stdout}"


def test_143m_f05_declared_debt_covers_deferred_rows(tmp_path: Path) -> None:
    """Before: a load error exposes two deferred import findings.
    During: suppress first both debt rows, then rerun with only one declaration.
    After: complete debt is clean and partial debt leaves the other row active.
    """
    source = """raise RuntimeError("roto")

def first():
    import scripts.no_a

def second():
    import scripts.no_b

if __name__ == "__main__":
    pass
"""
    repo = _fixture_repo(tmp_path, {"scripts/a.py": source})
    debt = repo / "debt.json"
    rows = [
        {
            "script": "scripts/a.py",
            "module": "scripts.no_a",
            "kind": "MODULO_ROTO",
            "owner": "WOT-2026-143m",
        },
        {
            "script": "scripts/a.py",
            "module": "scripts.no_b",
            "kind": "MODULO_ROTO",
            "owner": "WOT-2026-143m",
        },
    ]
    debt.write_text(json.dumps(rows), encoding="utf-8")
    complete = _run_guard(repo, "--staged", "scripts/a.py", "--debt-file", str(debt))
    assert complete.returncode == 0, (
        f"f-05: rc_completo={complete.returncode} salida={complete.stdout}"
    )
    assert complete.stdout.count("DEUDA suprimida") == 2, (
        f"f-05: deuda={complete.stdout}"
    )
    assert "scripts.no_a" in complete.stdout, f"f-05: salida={complete.stdout}"
    assert "scripts.no_b" in complete.stdout, f"f-05: salida={complete.stdout}"
    assert "MODULO_ROTO" not in complete.stdout, f"f-05: salida={complete.stdout}"

    debt.write_text(json.dumps(rows[:1]), encoding="utf-8")
    partial = _run_guard(repo, "--staged", "scripts/a.py", "--debt-file", str(debt))
    lines = partial.stdout.splitlines()
    findings = [line for line in lines if "MODULO_ROTO" in line]
    suppressed = [line for line in lines if "DEUDA suprimida" in line]
    assert partial.returncode == 1, (
        f"f-05: rc_parcial={partial.returncode} salida={partial.stdout}"
    )
    assert len(suppressed) == 1, f"f-05: deuda_parcial={suppressed}"
    assert len(findings) == 1, f"f-05: hallazgos_parcial={findings}"
    assert "scripts.no_a" in suppressed[0], f"f-05: deuda={suppressed[0]}"
    assert "scripts.no_b" in findings[0], f"f-05: hallazgo={findings[0]}"
