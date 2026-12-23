"""Verify that the gitleaks seed never exempts a repository path.

Before: the two delivered configurations contain a path allowlist that hides
         five operational surfaces from the generic-api-key detector.
During: parse both configurations and scan a temporary Git repository with a
        distinct synthetic GitHub PAT in each of those five surfaces.
After: the structural and behavioral tests fail if a path allowlist returns or
       if gitleaks does not report every route.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import string
import subprocess
from pathlib import Path
from typing import Any

import pytest


try:  # tomllib is stdlib on 3.11+; the motor supports 3.10 via the tomli dep.
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised on 3.10 only
    import tomli as tomllib  # type: ignore[no-redef]


ROOT: Path = Path(__file__).resolve().parents[2]
CONFIGS: tuple[Path, ...] = (
    ROOT / "agent_system" / "templates" / "gitleaks.config.toml",
    ROOT / ".gitleaks.toml",
)
ROUTES: tuple[str, ...] = (
    ".agent/collaboration/nota.md",
    ".agent/runtime/nota.md",
    "orchestrator_pipeline/nota.md",
    "execution_log.md",
    "CHANGELOG.md",
)


def _load_toml(config: Path) -> dict[str, Any]:
    """Load one configuration as a TOML mapping.

    Before: ``config`` points to a UTF-8 TOML file in the repository.
    During: read the file and pass its contents through the stdlib-compatible
            TOML parser selected above.
    After: return the parsed mapping, or propagate a parser/I/O failure.
    """
    return tomllib.loads(config.read_text(encoding="utf-8"))


def _path_keys(value: Any, location: str = "$") -> list[str]:
    """Find every TOML key named ``paths`` at any nesting level.

    Before: ``value`` is a parsed TOML value made of dictionaries, lists, and
            scalar values.
    During: recurse through dictionaries and lists while recording each exact
            location whose key is ``paths``.
    After: return all matching locations; an empty list means no path key was
           declared anywhere in the configuration.
    """
    found: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_location = f"{location}.{key}"
            if key == "paths":
                found.append(child_location)
            found.extend(_path_keys(child, child_location))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(_path_keys(child, f"{location}[{index}]"))
    return found


def _synthetic_github_pat() -> str:
    """Build a detector-shaped token without storing its complete prefix.

    Before: the test needs a token that gitleaks recognizes as a GitHub PAT,
            but no complete token may be present in a versioned file.
    During: join two prefix literals at runtime and choose 36 alphanumeric
            characters independently with ``secrets.choice``.
    After: return one fresh, detector-shaped synthetic token.
    """
    prefix = "gh" + "p_"
    alphabet = string.ascii_letters + string.digits
    return prefix + "".join(secrets.choice(alphabet) for _ in range(36))


def _clean_subprocess_environment() -> dict[str, str]:
    """Remove inherited Git configuration variables from child processes.

    Before: the current process environment may contain ``GIT_*`` variables
            that would change repository identity or commit behavior.
    During: copy the environment while excluding every key beginning with
            ``GIT_``.
    After: return an isolated environment suitable for the temporary scan.
    """
    return {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }


def _scan_config(config: Path, tmp_path: Path) -> tuple[int, set[str] | None]:
    """Scan five temporary routes and return gitleaks status and report files.

    Before: ``config`` is a candidate gitleaks TOML file and ``tmp_path`` is a
            pytest temporary directory; gitleaks must be installed.
    During: create and commit one distinct synthetic PAT per route, then run
            the production-shaped ``gitleaks detect`` command with its JSON
            report outside the temporary repository.
    After: return the process return code and the ``File`` values from the
           report, or ``None`` when gitleaks produced no report; missing gitleaks
           is a test failure rather than a skipped test.
    """
    if shutil.which("gitleaks") is None:
        pytest.fail("gitleaks no esta disponible; este test requiere el binario real")

    repo = tmp_path / "secret-repo"
    repo.mkdir()
    for route in ROUTES:
        target = repo / Path(route)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"token: {_synthetic_github_pat()}\n", encoding="utf-8")

    env = _clean_subprocess_environment()
    for command in (("git", "init", "--quiet"), ("git", "add", "-f", ".")):
        result = subprocess.run(
            command,
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"fallo al preparar el repositorio temporal: {command[1]}"
            )

    commit = subprocess.run(
        (
            "git",
            "-c",
            "user.name=Gitleaks Test",
            "-c",
            "user.email=gitleaks-test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "synthetic gitleaks fixtures",
        ),
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if commit.returncode != 0:
        raise AssertionError("fallo al crear el commit del repositorio temporal")

    report_path = tmp_path / "gitleaks-report.json"
    scan = subprocess.run(
        (
            "gitleaks",
            "detect",
            "--redact",
            "--source",
            ".",
            "--config",
            str(config.resolve()),
            "--exit-code",
            "1",
            "--log-opts=--all",
            "--report-format",
            "json",
            "--report-path",
            str(report_path),
        ),
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if not report_path.exists():
        return scan.returncode, None

    report = json.loads(report_path.read_text(encoding="utf-8"))
    findings = report if isinstance(report, list) else []
    files = {
        finding["File"]
        for finding in findings
        if isinstance(finding, dict) and isinstance(finding.get("File"), str)
    }
    return scan.returncode, files


def _assert_routes_detected(config: Path, tmp_path: Path) -> None:
    """Require a report, the detection exit code, and every expected route.

    Before: ``config`` and ``tmp_path`` can describe either the delivered seed
            or a deliberately broken control configuration.
    During: run the real scan helper and compare only report metadata, never
            token contents or raw subprocess output.
    After: return silently when all five routes were reported; otherwise raise
           ``AssertionError`` naming the missing report, code, or routes.
    """
    return_code, report_files = _scan_config(config, tmp_path)
    missing = (
        list(ROUTES)
        if report_files is None
        else [route for route in ROUTES if route not in report_files]
    )
    problems: list[str] = []
    if report_files is None:
        problems.append("falta el informe JSON de gitleaks")
    if return_code != 1:
        problems.append(f"rc de gitleaks esperado 1, obtenido {return_code}")
    if missing:
        problems.append("faltan rutas detectadas: " + ", ".join(missing))
    if problems:
        raise AssertionError(f"{config}: " + "; ".join(problems))


@pytest.mark.parametrize("config", CONFIGS, ids=lambda path: path.name)
def test_m01_no_allowlist_contains_paths(config: Path) -> None:
    """Ensure neither delivered config declares a path key.

    Before: load one of the two delivered gitleaks configurations.
    During: recursively inspect dictionaries and lists for the key ``paths``.
    After: assert that no path-key location exists at any TOML nesting level.
    """
    assert _path_keys(_load_toml(config)) == []


@pytest.mark.parametrize("config", CONFIGS, ids=lambda path: path.name)
def test_m02_all_routes_are_detected(config: Path, tmp_path: Path) -> None:
    """Ensure a synthetic PAT in every route blocks both delivered configs.

    Before: select one delivered config and a fresh temporary directory.
    During: scan a committed repository containing five distinct detector-shaped
            tokens, one on each route.
    After: require gitleaks rc 1, a JSON report, and all five route names.
    """
    _assert_routes_detected(config, tmp_path)


def test_control_broken_toml_fails_for_missing_report(tmp_path: Path) -> None:
    """Keep the behavior assertion red when the config cannot load.

    Before: create an invalid TOML configuration outside the repository.
    During: run the same report-based assertion used by m-02.
    After: verify that missing-report evidence raises ``AssertionError``.
    """
    broken = tmp_path / "broken.toml"
    broken.write_text("[[allowlists]\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="informe"):
        _assert_routes_detected(broken, tmp_path)


def test_control_path_allowlist_misses_execution_log(tmp_path: Path) -> None:
    """Keep the behavior assertion red when one route is path-allowlisted.

    Before: copy the delivered root configuration into a temporary file.
    During: append one valid path allowlist that hides only ``execution_log.md``
            and run the real five-route scan.
    After: verify that the assertion names the hidden route explicitly.
    """
    config = tmp_path / "path-allowlisted.toml"
    config.write_text(
        ROOT.joinpath(".gitleaks.toml").read_text(encoding="utf-8")
        + "\n[[allowlists]]\n"
        + 'description = "control path allowlist"\n'
        + 'paths = ["(^|/)execution_log[.]md$"]\n',
        encoding="utf-8",
    )
    with pytest.raises(
        AssertionError, match=r"toml: faltan rutas detectadas: execution_log[.]md$"
    ):
        _assert_routes_detected(config, tmp_path)


def test_control_missing_gitleaks_is_not_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Keep the behavior test fail-closed when the binary is absent.

    Before: replace executable discovery with a deterministic missing-binary
            result.
    During: call the real scan helper, which must use ``pytest.fail``.
    After: verify the missing dependency raises pytest's failure exception,
           never a skip or a green result.
    """
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(pytest.fail.Exception, match="gitleaks"):
        _scan_config(CONFIGS[0], tmp_path)
