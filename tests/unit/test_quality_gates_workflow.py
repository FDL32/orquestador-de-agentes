"""WOT-2026-010m: barriers for the additive xdist pilot in quality-gates.yml.

The pilot consumes the 011e opt-in capability (--xdist-workers) in CI WITHOUT
making xdist the gate: it is non-blocking, and the canonical serial run must
stay serial. These barriers fail if the pilot disappears OR if the canonical
run accidentally adopts xdist.
"""

import ast
import copy
import re
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from run_pytest_safe import normalize_pytest_args


def get_repo_root() -> Path:
    return Path(__file__).parent.parent.parent


def load_yaml_file(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def assert_ruff_steps_are_readonly(workflow: dict[str, Any]) -> None:
    """Protect declared workflow invocations from accidental Ruff autofix.

    This does not cover indirection, external config files, or shell obfuscation.
    An ``echo`` or comment containing ``ruff``/``--fix`` may therefore false-red.
    """
    ruff_steps: list[tuple[str, list[str]]] = []
    for job_name, job in workflow.get("jobs", {}).items():
        for step in job.get("steps", []):
            run = step.get("run")
            if not isinstance(run, str):
                continue
            normalized = re.sub(r"[\"\\']", "", run)
            if not re.search(r"(?<![\w-])ruff(?![\w-])", normalized):
                continue
            assert not re.search(
                r"--(unsafe-)?fix(-only)?\b|--unsafe-fixes\b|--fix=", normalized
            ), f"el paso Ruff del job {job_name!r} contiene autofix: {run!r}"
            assert not re.search(
                r'fix\s*=\s*(true|"true")', normalized, re.IGNORECASE
            ), f"el paso Ruff del job {job_name!r} activa fix por --config: {run!r}"
            ruff_steps.append((job_name, shlex.split(run)))

    assert ruff_steps, "no se encontró ningún paso que invoque el token ruff"

    lint_steps = [
        tokens
        for _, tokens in ruff_steps
        if re.search(
            r"(?<![\w-])ruff(?![\w-])"
            r"(?:(?:\s+--[^\s]+)(?:\s+[^\s-][^\s]*)?)*"
            r"\s+check(?:\s|$)",
            " ".join(tokens),
            re.IGNORECASE,
        )
    ]
    assert len(lint_steps) == 1, (
        f"debe existir exactamente un paso de lint Ruff; encontrados {len(lint_steps)}"
    )
    assert lint_steps[0] == ["uv", "run", "ruff", "check", "."], (
        "el paso de lint Ruff debe ser exactamente 'uv run ruff check .'"
    )


class TestQualityGatesXdistPilot:
    @pytest.fixture
    def workflow(self) -> dict[str, Any]:
        return load_yaml_file(
            get_repo_root() / ".github" / "workflows" / "quality-gates.yml"
        )

    @staticmethod
    def _pytest_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
        steps = workflow["jobs"]["quality-gates"]["steps"]
        return [s for s in steps if "run_pytest_safe.py" in str(s.get("run", ""))]

    @staticmethod
    def _canonical_step(workflow: dict[str, Any]) -> dict[str, Any]:
        """The canonical serial run: run_pytest_safe.py without --xdist-workers."""
        for s in TestQualityGatesXdistPilot._pytest_steps(workflow):
            if "--xdist-workers" not in str(s.get("run", "")):
                return s
        raise AssertionError("No canonical serial pytest step (without xdist) found")

    @staticmethod
    def _pilot_step(workflow: dict[str, Any]) -> dict[str, Any]:
        """The xdist pilot: run_pytest_safe.py with --xdist-workers."""
        for s in TestQualityGatesXdistPilot._pytest_steps(workflow):
            if "--xdist-workers" in str(s.get("run", "")):
                return s
        raise AssertionError("No xdist pilot step (--xdist-workers) found")

    def test_canonical_serial_run_still_exists(self, workflow):
        """The real gate: a serial run_pytest_safe.py with no xdist, blocking."""
        step = self._canonical_step(workflow)
        assert "--xdist-workers" not in str(step.get("run", "")), (
            "the canonical run must NOT use xdist"
        )
        # Blocking (continue-on-error is false/absent): it gates the job.
        assert not step.get("continue-on-error", False), (
            "the canonical run must stay a real (blocking) gate"
        )

    def test_xdist_pilot_exists(self, workflow):
        """FAIL-without barrier: the additive xdist pilot must be present."""
        step = self._pilot_step(workflow)
        assert "--xdist-workers" in str(step.get("run", "")), (
            "the pilot must invoke run_pytest_safe.py with --xdist-workers"
        )

    def test_xdist_pilot_is_non_blocking(self, workflow):
        """The pilot must be non-blocking (continue-on-error): the unit subset still
        has known non-parallel-safe tests (011e), so the pilot must never fail CI."""
        step = self._pilot_step(workflow)
        assert step.get("continue-on-error") is True, (
            "the xdist pilot must set continue-on-error: true (non-blocking)"
        )

    def test_pilot_uses_runner_not_raw_pytest(self, workflow):
        """The pilot reuses the runner's opt-in seam, not a raw `pytest -n`."""
        run = str(self._pilot_step(workflow).get("run", ""))
        assert "run_pytest_safe.py" in run, (
            "the pilot must go through scripts/run_pytest_safe.py (the 011e seam)"
        )

    def test_canonical_run_is_not_continue_on_error(self, workflow):
        """Guard against the canonical run being silently softened to non-blocking."""
        step = self._canonical_step(workflow)
        assert step.get("continue-on-error", False) is False

    def test_ruff_lint_step_is_exactly_readonly(self, workflow):
        """The real workflow has only a read-only, exact Ruff lint step."""
        assert_ruff_steps_are_readonly(workflow)

    @pytest.mark.parametrize(
        ("case", "expected_reason"),
        [
            ("E1", "autofix"),
            ("E2", "autofix"),
            ("E4", "autofix"),
            ("E4b", "autofix"),
            ("python-fix", "autofix"),
            ("config-fix", "activa fix"),
            ("fix-equals", "autofix"),
            ("M1", "autofix"),
            ("M2", "autofix"),
            ("quoted-ruff", "autofix"),
            ("legit-format", None),
            ("second-lint", "exactamente un paso de lint"),
        ],
    )
    def test_ruff_workflow_rejects_autofix_and_duplicate_lint(
        self, workflow, case, expected_reason
    ):
        mutated = copy.deepcopy(workflow)
        if case == "E4":
            mutated["jobs"]["autofix"] = {
                "runs-on": "ubuntu-latest",
                "steps": [{"run": "uv run ruff check --fix ."}],
            }
        else:
            run = {
                "E1": "uv run ruff --config pyproject.toml check --fix .",
                "E2": "uv run ruff check --fix .",
                "E4b": "uv run ruff check --unsafe-fixes .",
                "python-fix": "python -m ruff check --fix .",
                "config-fix": "uv run ruff --config fix=true check .",
                "fix-equals": 'uv run ruff check --fix="true" .',
                "M1": "uv run .venv/bin/ruff check --fix .",
                "M2": "bash -c 'ruff check --fix .'",
                "quoted-ruff": 'uv run r"uff" check --fix .',
                "legit-format": "uv run ruff format --check src/",
                "second-lint": "uv run ruff --config x check",
            }[case]
            mutated["jobs"]["quality-gates"]["steps"].append({"run": run})

        if expected_reason is None:
            assert_ruff_steps_are_readonly(mutated)
        else:
            with pytest.raises(AssertionError, match=expected_reason):
                assert_ruff_steps_are_readonly(mutated)


class TestQualityGatesLevelAllFilter(TestQualityGatesXdistPilot):
    """DoD-B (WOT-2026-235c): --level all en el paso canonico excluye eval."""

    @staticmethod
    def _extract_level(run: str) -> str:
        tokens = shlex.split(run)
        if "--level" in tokens:
            return tokens[tokens.index("--level") + 1]
        return "unit"

    @staticmethod
    def _collected_count(tmp_path: Path, marker_expr: str) -> int:
        eval_test = tmp_path / "test_control_eval.py"
        eval_test.write_text(
            "import pytest\n\n"
            "@pytest.mark.eval\n"
            "def test_control_eval():\n"
            "    assert True\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-m",
                marker_expr,
                "-p",
                "no:cacheprovider",
                str(eval_test),
            ],
            cwd=get_repo_root(),
            capture_output=True,
            text=True,
            check=False,
        )
        return result.stdout.count("::test_control_eval")

    def test_canonical_step_level_all_deselects_eval_control(self, workflow, tmp_path):
        run = str(TestQualityGatesXdistPilot._canonical_step(workflow).get("run", ""))
        level = self._extract_level(run)
        assert level == "all", (
            f"el paso canonico debe invocar --level all; nivel real detectado: {level!r}"
        )
        marker_expr = normalize_pytest_args([], level)[1]
        assert self._collected_count(tmp_path, marker_expr) == 0, (
            "con --level all, un test marcado @pytest.mark.eval no debe seleccionarse"
        )

    @pytest.mark.parametrize(
        ("raw_args", "level", "esperado"),
        [
            (["-m", "eval"], "unit", 1),
            (["-m", "not integration"], "unit", 1),
            ([], "all", 0),
        ],
        ids=["m_eval", "expresion_antigua", "all"],
    )
    def test_251c_c04_el_control_se_recoge_y_all_lo_quita(
        self, tmp_path, raw_args, level, esperado
    ):
        """Before: a marked eval control test and a marker expression are given.
        During: normalizes the expression and counts real pytest collection.
        After: unit controls collect it while all excludes it.
        """
        expresion = normalize_pytest_args(raw_args, level)[1]
        recogidas = self._collected_count(tmp_path, expresion)
        assert recogidas == esperado, f"c-04 recogidas: {recogidas}"

    def test_251c_c04_sin_level_all_el_nivel_es_unit(self, workflow):
        """Before: the canonical workflow step invokes the all-level runner.
        During: removes its all-level flag and extracts the fallback level.
        After: the real step is all and the mutant fallback is unit.
        """
        run = str(TestQualityGatesXdistPilot._canonical_step(workflow).get("run", ""))
        mutated_run = run.replace("--level all", "")
        level = self._extract_level(mutated_run)
        assert "--level all" in run, f"c-04 paso: {run!r}"
        assert level == "unit", f"c-04 nivel: {level}"


# WOT-2026-235g: the only eval tests that GitHub may leave out.
EVAL_DESELECTED = [
    "tests/unit/test_check_agent_write_enforced.py::"
    "test_frontmatter_external_allow_is_not_rendered_by_opencode",
    "tests/unit/test_check_agent_write_enforced.py::"
    "test_frontmatter_external_allow_renders_when_injected_in_config",
    "tests/unit/test_check_agent_write_enforced.py::"
    "test_real_opencode_auditor_permissions_from_repo_root",
    "tests/unit/test_ensemble_dispatch.py::"
    "test_210a_verificador_is_listed_by_real_opencode_metadata",
    "tests/unit/test_ensemble_dispatch.py::"
    "test_210a_verificador_permissions_are_effectively_read_only",
]


class TestQualityGatesEvalStep(TestQualityGatesXdistPilot):
    """Barriers for the WOT-2026-235d non-blocking eval workflow step."""

    @staticmethod
    def _joined_run(step: dict[str, Any]) -> str:
        """Return the step script with its shell line continuations joined."""
        return re.sub(r"\\\n\s*", " ", str(step.get("run", "")))

    @staticmethod
    def _eval_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
        command = (
            r"(?m)^\s*uv run python scripts/run_pytest_safe\.py "
            r'--level unit (?:--allow-full-unit\s+"[^"]*"\s+)?-- -m eval -q -rA(?:\s+--deselect=\S+)*(?:\s+>.*)?\s*$'
        )
        return [
            step
            for step in TestQualityGatesXdistPilot._pytest_steps(workflow)
            if re.search(command, TestQualityGatesEvalStep._joined_run(step))
        ]

    @classmethod
    def _eval_step(cls, workflow: dict[str, Any]) -> dict[str, Any]:
        steps = cls._eval_steps(workflow)
        assert len(steps) == 1, (
            f"debe existir exactamente un paso eval; encontrados {len(steps)}"
        )
        return steps[0]

    @staticmethod
    def _eval_pytest_args(step: dict[str, Any]) -> tuple[str, list[str]]:
        run = TestQualityGatesEvalStep._joined_run(step)
        command_match = re.search(
            r"(?m)^\s*(uv run python scripts/run_pytest_safe\.py "
            r'--level unit (?:--allow-full-unit\s+"[^"]*"\s+)?-- -m eval -q -rA(?:\s+--deselect=\S+)*)(?:\s+>.*)?\s*$',
            run,
        )
        assert command_match, "el paso eval debe contener el comando exacto del runner"
        tokens = shlex.split(command_match.group(1))
        level_index = tokens.index("--level")
        level = tokens[level_index + 1]
        separator_index = tokens.index("--")
        return level, tokens[separator_index + 1 :]

    @staticmethod
    def _summary_parser_script(step: dict[str, Any]) -> str:
        run = str(step.get("run", ""))
        parser_match = re.search(r"<<'PY'\n(?P<script>.*?)\nPY\n", run, re.DOTALL)
        assert parser_match, "el paso eval debe contener el parser Python embebido"
        return textwrap.dedent(parser_match.group("script"))

    @staticmethod
    def _collected_control_counts(
        tmp_path: Path, pytest_args: list[str]
    ) -> tuple[int, int]:
        eval_test = tmp_path / "test_control_eval.py"
        plain_test = tmp_path / "test_control_plain.py"
        eval_test.write_text(
            "import pytest\n\n"
            "@pytest.mark.eval\n"
            "def test_control_eval():\n"
            "    assert True\n",
            encoding="utf-8",
        )
        plain_test.write_text(
            "def test_control_plain():\n    assert True\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                *pytest_args,
                "-p",
                "no:cacheprovider",
                str(eval_test),
                str(plain_test),
            ],
            cwd=get_repo_root(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return (
            result.stdout.count("::test_control_eval"),
            result.stdout.count("::test_control_plain"),
        )

    def test_eval_step_exists_once_and_is_non_blocking(self, workflow):
        """The eval runner is additive and cannot block the quality-gates job."""
        step = self._eval_step(workflow)
        assert step.get("continue-on-error") is True, (
            "el paso eval debe declarar continue-on-error: true"
        )
        blocking_eval_steps = [
            candidate
            for candidate in self._pytest_steps(workflow)
            if "-m eval" in str(candidate.get("run", ""))
            and candidate.get("continue-on-error", False) is not True
        ]
        assert not blocking_eval_steps, "ningun paso eval puede ser bloqueante"

    def test_eval_step_publishes_summary_and_conditional_warning(self, workflow):
        """The non-blocking result remains visible in the Actions run."""
        run = str(self._eval_step(workflow).get("run", ""))
        assert "$GITHUB_STEP_SUMMARY" in run
        assert "EVAL_SUMMARY: rc=" in run
        assert "FAILED:" in run
        assert "failed_nodeids" in run
        conditional_warning = re.search(
            r'if \[ "\$eval_rc" -ne 0 \]; then(?P<body>.*?)\n\s*fi',
            run,
            re.DOTALL,
        )
        assert conditional_warning, (
            "la anotacion eval debe estar condicionada a un rc distinto de cero"
        )
        assert "::warning title=eval failures::" in conditional_warning.group("body")

    def test_eval_summary_parser_reports_real_counts_from_failing_runner(
        self, workflow, tmp_path
    ):
        """The embedded parser must handle pytest -q's undecorated summary line."""
        control = tmp_path / "test_eval_summary_control.py"
        control.write_text(
            "import pytest\n\n"
            "@pytest.mark.eval\n"
            "def test_eval_passes():\n"
            "    assert True\n\n"
            "@pytest.mark.eval\n"
            "def test_eval_fails():\n"
            "    assert False\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-m",
                "eval",
                "-q",
                "-rA",
                str(control),
            ],
            cwd=get_repo_root(),
            capture_output=True,
            text=True,
            check=False,
        )
        eval_rc = result.returncode
        assert eval_rc != 0, result.stdout + result.stderr

        output_file = tmp_path / "eval-output.log"
        output_file.write_text(result.stdout + result.stderr, encoding="utf-8")
        parser_file = tmp_path / "eval-summary-parser.py"
        parser_file.write_text(
            self._summary_parser_script(self._eval_step(workflow)), encoding="utf-8"
        )
        parsed = subprocess.run(
            [sys.executable, str(parser_file), str(output_file), str(eval_rc)],
            cwd=get_repo_root(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert parsed.returncode == 0, parsed.stdout + parsed.stderr
        assert "EVAL_SUMMARY: rc=1 passed=1 failed=1" in parsed.stdout

    def test_eval_step_selects_only_eval_control_with_exact_runner_args(
        self, workflow, tmp_path
    ):
        """The exact unit runner command selects marked controls only."""
        level, raw_args = self._eval_pytest_args(self._eval_step(workflow))
        assert level == "unit"
        assert raw_args == [
            *("-m", "eval", "-q", "-rA"),
            *(f"--deselect={nodeid}" for nodeid in EVAL_DESELECTED),
        ]
        normalized_args = normalize_pytest_args(raw_args, level)
        eval_count, plain_count = self._collected_control_counts(
            tmp_path, normalized_args
        )
        assert eval_count == 1
        assert plain_count == 0

    def test_235g_only_the_eval_step_deselects_and_each_entry_hits_one_test(
        self, workflow
    ):
        """GitHub leaves out five existing eval tests, and nothing by accident.

        pytest deselects by PREFIX: an entry must not reach a second eval test.
        """
        steps = [
            str(step.get("run", ""))
            for step in workflow["jobs"]["quality-gates"]["steps"]
        ]
        assert sum(run.count("--deselect") for run in steps) == len(EVAL_DESELECTED)
        for nodeid in EVAL_DESELECTED:
            path, name = nodeid.split("::")
            tree = ast.parse((get_repo_root() / path).read_text(encoding="utf-8"))
            hits = [
                node.name
                for node in tree.body
                if isinstance(node, ast.FunctionDef)
                and node.name.startswith(name)
                and "pytest.mark.eval" in map(ast.unparse, node.decorator_list)
            ]
            assert hits == [name], nodeid

    def test_mutant_all_level_without_eval_marker_deselects_eval_control(
        self, workflow, tmp_path
    ):
        """The all-level no-marker mutant must exclude eval in a real subprocess."""
        step = self._eval_step(workflow)
        _, raw_args = self._eval_pytest_args(step)
        mutated_args = [arg for arg in raw_args if arg not in {"-m", "eval"}]
        normalized_args = normalize_pytest_args(mutated_args, "all")
        eval_count, plain_count = self._collected_control_counts(
            tmp_path, normalized_args
        )
        assert eval_count == 0
        assert plain_count == 1

    def test_canonical_step_remains_blocking_and_without_eval(self, workflow):
        """The canonical --level all gate remains unchanged in its contract."""
        step = self._canonical_step(workflow)
        run = str(step.get("run", ""))
        assert "--level all" in run
        assert "-m eval" not in run
        assert step.get("continue-on-error", False) is False

    def test_eval_step_has_no_credential_literals(self, workflow):
        """The added step must not introduce credential-shaped literals."""
        run = str(self._eval_step(workflow).get("run", ""))
        assert not re.search(r"token|secret|api_key|password", run, re.IGNORECASE)
