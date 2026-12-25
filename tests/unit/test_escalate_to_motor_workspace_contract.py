"""Contract tests preventing destination and motor workspace contradictions."""

from __future__ import annotations

import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
PROMPT = ROOT / "prompts" / "escalate_to_motor.md"
SKILL = ROOT / "skills" / "escalate-to-motor" / "SKILL.md"


def _read(path: Path) -> str:
    """Read a real contract file so tests do not drift from production text."""

    return path.read_text(encoding="utf-8")


def _section(text: str, title: str, level: int = 2) -> str:
    """Extract a titled section and fail when the contract title is missing."""

    lines = text.splitlines()
    wanted = f"{'#' * level} {title}"
    try:
        start = lines.index(wanted)
    except ValueError as exc:
        raise AssertionError(f"Missing contract section: {title}") from exc
    prefix = "#" * level + " "
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].startswith(prefix) and not lines[index].startswith(
            "#" * (level + 1)
        ):
            end = index
            break
    return "\n".join(lines[start:end])


def _normalized(text: str) -> str:
    """Normalize layout while retaining all contract words and punctuation."""

    return re.sub(r"\s+", " ", text).strip()


def _bash_blocks(text: str) -> list[str]:
    """Return every bash block so command-path checks cover the whole prompt."""

    blocks = re.findall(r"```bash\s*(.*?)```", text, flags=re.DOTALL)
    assert blocks, "Expected at least one bash block"
    return blocks


def _bullet_points(text: str) -> list[str]:
    """Join wrapped bullet lines so comparisons do not break when prose is reflowed."""

    points: list[list[str]] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.startswith("- "):
            if current:
                points.append(current)
            current = [line]
        elif current and line.startswith("  "):
            current.append(line)
        elif current:
            points.append(current)
            current = []
    if current:
        points.append(current)
    assert points, "Expected at least one bullet point"
    return [_normalized("\n".join(point)) for point in points]


def test_069b_b01_workspace_is_the_motor_workspace() -> None:
    """Prevent the route definition from sending motor-backlog checks to the destination."""

    section = _section(_read(PROMPT), "1.bis Como resolver las rutas (no las adivines)")
    workspace_points = [
        point
        for point in _bullet_points(section)
        if point.startswith("- `<workspace>`:")
    ]
    assert workspace_points and len(workspace_points) == 1
    workspace_point = workspace_points[0]
    assert "motor_workspace_root" in workspace_point
    assert "workspace DEL MOTOR" in workspace_point
    assert "No son dos sitios" not in workspace_point
    assert "en la topologia normal" not in workspace_point


@pytest.mark.parametrize(
    "relative", ["prompts/escalate_to_motor.md", "skills/escalate-to-motor/SKILL.md"]
)
def test_069b_b02_b03_no_backlog_or_inbox_under_the_destination(relative: str) -> None:
    """Prevent either contract file from directing backlog access under destination_root."""

    text = _read(ROOT / relative)
    routes = re.findall(r"<(?:destination_root|workspace)>/[^\s`'\"(),;]+", text)
    assert routes, f"Expected routes in {relative}"
    forbidden = {
        route
        for route in routes
        if route.startswith("<destination_root>/")
        and any(
            name in route for name in ("backlog.md", "backlog_done.md", "backlog_inbox")
        )
    }
    assert not forbidden
    motor_routes = [
        route
        for route in routes
        if route.startswith("<workspace>/")
        and any(
            name in route for name in ("backlog.md", "backlog_done.md", "backlog_inbox")
        )
    ]
    assert motor_routes, f"Expected a motor-workspace backlog route in {relative}"


def test_069b_b04_the_command_reads_the_id_cell() -> None:
    """Prevent the id lookup from matching prose, dependencies, or only one table shape."""

    subsection = _section(
        _section(
            _read(PROMPT), "2. Antes de redactar: el anti-duplicado es OBLIGATORIO"
        ),
        "Antes de citar un `WOT-id`",
        level=3,
    )
    command = re.search(r'grep -nE "([^"]+)"', subsection)
    assert command is not None, "Expected the id-cell grep pattern"
    pattern = command.group(1).replace("<WOT-id>", "WOT-2026-069b")
    matcher = re.compile(pattern)
    toy_rows = [
        "| Prioridad | WOT-2026-069b | defecto",
        "| WOT-2026-069b | defecto",
        "| WOT-2026-069a | defecto menciona WOT-2026-069b |",
        "| A | B | WOT-2026-069b | dependencia",
        "| WOT-2026-069b-extra | defecto",
        "| WOT-2026-069bb | defecto",
        "prosa WOT-2026-069b fuera de tabla",
    ]
    matches = [line for line in toy_rows if matcher.search(line)]
    assert matches == toy_rows[:2]
    normalized = _normalized(subsection)
    assert '"<workspace>/.agent/collaboration/backlog.md"' in normalized
    assert '"<workspace>/.agent/collaboration/_archive/backlog_done.md"' in normalized


def test_069b_b05_workspace_paths_are_quoted_in_commands() -> None:
    """Prevent shell backslash handling from changing every workspace lookup command."""

    blocks = _bash_blocks(_read(PROMPT))
    occurrences = 0
    for block in blocks:
        for line in block.splitlines():
            for match in re.finditer(r"<workspace>", line):
                occurrences += 1
                quoted_routes = list(re.finditer(r'"[^"\n]*<workspace>[^"\n]*"', line))
                assert any(
                    quoted.start() <= match.start() < quoted.end()
                    for quoted in quoted_routes
                ), line
    assert occurrences > 0


def test_069b_b06_the_four_outcomes_are_stated() -> None:
    """Prevent the decision tree from losing an outcome or its fail-closed meaning."""

    subsection = _section(
        _section(
            _read(PROMPT), "2. Antes de redactar: el anti-duplicado es OBLIGATORIO"
        ),
        "Antes de citar un `WOT-id`",
        level=3,
    )
    outcomes = [point.lower() for point in _bullet_points(subsection)]
    assert outcomes and len(outcomes) == 4
    assert "es el tuyo" in outcomes[0] and "citalo" in outcomes[0]
    assert "es otro defecto" in outcomes[1] and "no lo cites" in outcomes[1]
    assert "rc 1" in outcomes[2]
    assert "no hay fila" in outcomes[2]
    assert "no esta asignado a nada que puedas ver" in outcomes[2]
    assert "no significa que este libre" in outcomes[2]
    assert "fusionador" in outcomes[2]
    assert "rc 2" in outcomes[3]
    assert "no hay via" in outcomes[3]
    assert "sin comprobar" in outcomes[3]
    assert "no lo cites" in outcomes[3] and "ni lo des por libre" in outcomes[3]


def test_069b_b07_the_row_without_id_cites_no_wot_id() -> None:
    """Prevent an unassigned escalation row from smuggling a WOT id into its fields."""

    subsection = _normalized(
        _section(
            _section(
                _read(PROMPT), "2. Antes de redactar: el anti-duplicado es OBLIGATORIO"
            ),
            "Antes de citar un `WOT-id`",
            level=3,
        )
    )
    assert "ESCALADO-MOTOR-<slug> (sin id WOT asignado)" in subsection
    assert (
        "ni su condicion de reactivacion ni su dependencia citan un `WOT-id`"
        in subsection
    )


def test_069b_b08_a_missing_dedupe_is_declared() -> None:
    """Prevent a missing motor route from being misreported as a completed dedupe."""

    subsection = _normalized(
        _section(
            _section(
                _read(PROMPT), "2. Antes de redactar: el anti-duplicado es OBLIGATORIO"
            ),
            "Antes de citar un `WOT-id`",
            level=3,
        )
    )
    assert '"dedupe no hecho: sin acceso al backlog del motor"' in subsection
    assert "no se presenta como hecho" in subsection


def test_069b_b12_directory_searches_are_recursive() -> None:
    """Prevent recursive directory searches from silently becoming single-file searches."""

    blocks = _bash_blocks(_read(PROMPT))
    recursive_directory_searches = []
    for block in blocks:
        for line in block.splitlines():
            if "grep" not in line:
                continue
            directory_routes = re.findall(r'"[^"\n]*/"', line)
            for route in directory_routes:
                recursive_directory_searches.append((line, route))
                options = re.search(r"\bgrep\s+(-\S+)", line)
                assert options and "r" in options.group(1), line
    assert recursive_directory_searches
