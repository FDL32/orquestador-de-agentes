"""Contract tests for the versioned flight prompt templates.

Before: the two template files and their declared-marker header exist in the
repository, or a fixture supplies candidate Markdown text.
During: parse declared and body markers, then validate portability and marker
coverage invariants, including malformed marker syntax.
After: valid production templates parse successfully; each malformed fixture
raises ``ValueError`` with an actionable reason.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest


TEMPLATES_DIR = Path(__file__).parents[2] / "prompts" / "vuelo_pilares_templates"
CANON_PATH = (
    Path(__file__).parents[2] / ".agent" / "rules" / "common" / "vuelo_pilares.md"
)
TEMPLATE_PATHS = (
    TEMPLATES_DIR / "LATIDO_PLANTILLA.md",
    TEMPLATES_DIR / "ARRANQUE_PLANTILLA.md",
)
REQUIRED_MARKERS_BY_TEMPLATE: dict[Path, frozenset[str]] = {
    TEMPLATE_PATHS[0]: frozenset({"MOTOR_ROOT"}),
    TEMPLATE_PATHS[1]: frozenset({"HEAD_SHA"}),
}
ABSOLUTE_ROUTE_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|/home/|/Users/|\\\\[^\\/\s]+[\\/][^\\/\s]+)"
)
UPPER_TOKEN_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
ANY_TOKEN_RE = re.compile(r"\{\{[^{}]*\}\}")
VALID_TOKEN_RE = re.compile(r"\{\{[A-Za-z0-9_]*\}\}")
HEADER_RE = re.compile(r"\A<!-- Marcadores declarados: (.*?) -->")
KNOWN_CRITERION_FRAGMENTS = (
    "IM fresco por ticket",
    "una ronda de lentes a la vez",
    "IM<2",
    "IM vivos <2",
    "no hay APTO con brief",
    "para avanzar otra tarea durante la espera",
    "cada 6 h",
    "6 horas",
    "máximo de 5 entradas",
    "maximo 5 entradas",
    "sha12 coincide",
    "Builder vivo",
    "ninguna sesión fuera del roster",
    "dos IM en paralelo",
    "objetivo y tope",
    "protocolo de escalada",
    "cambio de cuenta según tokens",
    "el usuario no es cuello de botella",
    "sin push",
    "puedes lanzar el rotador",
    "lo lanza la supervisora",
    "asienta (settle) todo CO fuera de la terna",
    "conteo esperado",
    "conteo medido",
    "como primer paso",
    "ejecuta el paso K-93",
)


def parse_template(text: str) -> tuple[set[str], set[str]]:
    """Parse and validate one template's declared and used markers.

    Before: ``text`` is complete UTF-8 Markdown for one flight prompt
    template, beginning with a declared-marker header.
    During: extract the header list, validate every token's uppercase syntax,
    compare declarations with body usage, and reject machine-absolute routes.
    After: return the declared and body marker sets, or raise ``ValueError``
    naming the violated template invariant.
    """
    if ABSOLUTE_ROUTE_RE.search(text):
        raise ValueError("template contains an absolute route")
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    declared = {token.strip("{}<>") for token in header.group(1).split()}
    if not declared:
        raise ValueError("template declares no markers")
    body_text = text[header.end() :]
    unbalanced = VALID_TOKEN_RE.sub("", text)
    if "{" in unbalanced or "}" in unbalanced:
        raise ValueError("unbalanced marker braces")
    all_tokens = set(ANY_TOKEN_RE.findall(body_text))
    if not all_tokens:
        raise ValueError("template has no markers")
    invalid = all_tokens - set(UPPER_TOKEN_RE.findall(text))
    if invalid:
        raise ValueError("template contains malformed marker")
    body = {token.strip("{}") for token in UPPER_TOKEN_RE.findall(body_text)}
    missing = declared - body
    if missing:
        raise ValueError("declared marker is unused")
    orphaned = body - declared
    if orphaned:
        raise ValueError("body marker is undeclared")
    return declared, body


def mutate_once(source: str, old: str, new: str) -> str:
    """Apply one exact fixture mutation, guarding against fragile tests."""
    assert source.count(old) == 1, f"fixture fragment is not unique: {old!r}"
    return source.replace(old, new)


def assert_no_criterion_fragments(text: str) -> None:
    """Reject literal canon criteria copied into a template body.

    Before: ``text`` is a complete template with its marker header.
    During: remove the header and scan the body against the explicit list of
    canon-derived criterion fragments.
    After: return silently when no criterion is copied; otherwise raise
    ``ValueError`` naming the first matching fragment.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    matches = [fragment for fragment in KNOWN_CRITERION_FRAGMENTS if fragment in body]
    if matches:
        raise ValueError(f"criterion fragment copied: {matches[0]}")


def assert_required_markers(template_path: Path, declared: set[str]) -> None:
    """Require every marker required by a portable template.

    Before: ``declared`` is the marker set already validated by
    :func:`parse_template`.
    During: look up the required set for ``template_path``.
    After: return silently when every required marker is declared; otherwise
    raise ``ValueError`` naming the first missing marker.
    """
    required = REQUIRED_MARKERS_BY_TEMPLATE.get(template_path, frozenset())
    missing = sorted(required - declared)
    if missing:
        raise ValueError(f"missing required marker: {missing[0]}")


def read_pillar_state(canon_text: str, pillar: str) -> str:
    """Read one pillar's ESTADO column from the real canon index.

    Before: ``canon_text`` is the complete canonical pillar index.
    During: locate the row whose first cell is exactly ``pillar``.
    After: return its ESTADO cell; raise ``ValueError`` if the row is missing.
    """
    row_re = re.compile(rf"^\| {re.escape(pillar)} \|.*\|$", re.MULTILINE)
    match = row_re.search(canon_text)
    if match is None:
        raise ValueError(f"pillar {pillar} is missing from canon")
    cells = [c.strip() for c in match.group(0).strip("|").split("|")]
    return cells[2]


def assert_pillar_cited_with_state(text: str, pillar: str, state: str) -> None:
    """Require one exact citation of pillar with its real state.

    Before: ``text`` is a complete template with its marker header.
    During: scan the body after the header for ``PILLAR (STATE`` citations.
    After: return silently on exactly one match; raise ``ValueError`` if the
    pillar/state citation is absent, or if it appears more than once.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    pattern = re.compile(rf"\b{re.escape(pillar)}\s*\(\s*{re.escape(state)}\b")
    count = len(pattern.findall(body))
    if count == 0:
        raise ValueError(f"template does not cite {pillar} with state {state}")
    if count > 1:
        raise ValueError(f"template cites {pillar} more than once")


def test_real_templates_have_complete_portable_marker_contract() -> None:
    for path in TEMPLATE_PATHS:
        declared, used = parse_template(path.read_text(encoding="utf-8"))
        assert_required_markers(path, declared)
        assert declared == used


def test_real_templates_do_not_copy_canon_criteria() -> None:
    for path in TEMPLATE_PATHS:
        assert_no_criterion_fragments(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("pillar", ["P28", "P29"])
def test_real_templates_cite_pillar_with_its_real_state(pillar: str) -> None:
    canon_text = CANON_PATH.read_text(encoding="utf-8")
    state = read_pillar_state(canon_text, pillar)
    for path in TEMPLATE_PATHS:
        assert_pillar_cited_with_state(path.read_text(encoding="utf-8"), pillar, state)


def extract_relevo_block(text: str) -> str:
    """Extract LATIDO step 9 without accepting evidence from later steps."""
    start = text.find("9. Contexto y relevo:")
    if start < 0:
        return ""
    end = text.find("\n\n10.", start)
    return text[start:] if end < 0 else text[start:end]


# Frases que niegan expresamente las condiciones retiradas: se admite una vez cada una.
RETIRED_CONDITION_NEGATIONS = (
    "No hay GO, objetivo ni ventana de no-relevo.",
    "Sin GO, sin ventana de no-relevo y sin objetivo:",
)
RETIRED_ANYWHERE_RE = re.compile(
    r"\bGO\b|GO_MENSAJE|\bP(?:4|6|23)\b|350(?:[ .]?000|k\b)|"
    r"AJUSTE INTERINO|PROPUESTA_RELEVO_POR_TOKENS"
)
RETIRED_IN_RELEVO_RE = re.compile(r"ventana|objetivo", re.IGNORECASE)
LATIDO_RELEVO_BLOCKS = (("9. Contexto y relevo:", "\n\n10."),)
ARRANQUE_RELEVO_BLOCKS = (
    ("3a. Relevo por medicion", "\n3b."),
    ("5. PRIMEROS PASOS", "\n5b."),
)
LATIDO_RELEVO_REQUIRED = (
    "now del tramo mayor o igual que 500000",
    "compactacion",
    "cambio de transcript del hilo",
    "NO_MEDIDO persistente",
    "PREPARA con now del tramo mayor o igual que 400000",
    "SIN Fase A ni RELEVO LISTO",
    "las ejecuta la supervisora vigente",
    "solo con LIMITE persistido",
    "No hay GO, objetivo ni ventana de no-relevo.",
)
ARRANQUE_RELEVO_REQUIRED = (
    "Sin GO, sin ventana de no-relevo y sin objetivo:",
    "now mayor o igual que 500000",
    "compactacion",
    "cambio de transcript del hilo",
    "NO_MEDIDO persistente",
    "now mayor o igual que 400000",
    "NO hay Fase A ni RELEVO LISTO",
    "las ejecuta la supervisora vigente",
    "solo con LIMITE persistido",
)


def extract_block(text: str, start_marker: str, end_marker: str) -> str:
    """Return one step, whitespace-normalized, or an empty string if absent."""
    start = text.find(start_marker)
    end = text.find(end_marker, start)
    if start < 0 or end < 0:
        return ""
    return " ".join(text[start:end].split())


def assert_no_retired_relevo_conditions(
    text: str,
    relevo_blocks: tuple[tuple[str, str], ...] = (),
) -> None:
    """Reject the retired GO, objective, window and 350000 relevo conditions.

    Before: ``text`` is a complete template with its marker header.
    During: drop each explicit negation once, scan the whole body for GO, the
    retired pillars and 350000, and the relevo blocks for window/objective.
    After: return silently when none reappears; otherwise raise ``ValueError``.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    scanned = [(RETIRED_ANYWHERE_RE, " ".join(body.split()))]
    for start_marker, end_marker in relevo_blocks:
        block = extract_block(body, start_marker, end_marker)
        if not block:
            raise ValueError(f"relevo block is missing: {start_marker}")
        scanned.append((RETIRED_IN_RELEVO_RE, block))
    for pattern, fragment in scanned:
        for negation in RETIRED_CONDITION_NEGATIONS:
            fragment = fragment.replace(negation, "", 1)
        match = pattern.search(fragment)
        if match:
            raise ValueError(f"retired relevo condition: {match.group(0)}")


def assert_relevo_is_by_measurement(
    text: str,
    relevo_blocks: tuple[tuple[str, str], ...],
    required: tuple[str, ...],
) -> None:
    """Require the current relevo rule inside its step and no retired condition.

    Before: ``text`` is a complete LATIDO or ARRANQUE template.
    During: check the required literals inside the first relevo block only, then
    run :func:`assert_no_retired_relevo_conditions`.
    After: return silently or raise ``ValueError`` naming the invariant.
    """
    block = extract_block(text, *relevo_blocks[0])
    for literal in required:
        if literal not in block:
            raise ValueError(f"relevo rule is missing: {literal}")
    assert_no_retired_relevo_conditions(text, relevo_blocks)


RELEVO_RULES = {
    "latido": (TEMPLATE_PATHS[0], LATIDO_RELEVO_BLOCKS, LATIDO_RELEVO_REQUIRED),
    "arranque": (TEMPLATE_PATHS[1], ARRANQUE_RELEVO_BLOCKS, ARRANQUE_RELEVO_REQUIRED),
}


@pytest.mark.parametrize("name", RELEVO_RULES)
def test_real_template_relevo_is_by_measurement(name: str) -> None:
    path, blocks, required = RELEVO_RULES[name]
    assert_relevo_is_by_measurement(path.read_text(encoding="utf-8"), blocks, required)


def test_real_handoff_has_no_retired_relevo_conditions() -> None:
    assert_no_retired_relevo_conditions(
        (TEMPLATES_DIR / "HANDOFF_PLANTILLA.md").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize(
    "reintroduced",
    [
        "Exige GO nuevo del usuario.",
        "Cita {{GO_MENSAJE_ID}}.",
        "Exige P6.",
        "Exige P23.",
        "Exige el objetivo cerrado.",
        "Exige la ventana de no-relevo abierta.",
        "Pide relevo a 350000.",
        "Pide relevo a ~350k.",
        "No hay GO, objetivo ni ventana de no-relevo. Sin GO no hay relevo.",
    ],
)
@pytest.mark.parametrize(
    ("name", "anchor"),
    [
        ("latido", "Si no, OK."),
        ("arranque", "OK, el resto: no prepares relevo."),
        ("arranque", "y despues el latido propio."),
    ],
)
def test_reintroduced_retired_condition_fails_on_real_template(
    name: str, anchor: str, reintroduced: str
) -> None:
    path, blocks, required = RELEVO_RULES[name]
    candidate = mutate_once(
        path.read_text(encoding="utf-8"), anchor, f"{anchor} {reintroduced}"
    )
    with pytest.raises(ValueError, match="retired relevo condition"):
        assert_relevo_is_by_measurement(candidate, blocks, required)


def test_reintroduced_350000_fails_on_real_handoff() -> None:
    text = (TEMPLATES_DIR / "HANDOFF_PLANTILLA.md").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="retired relevo condition: 350000"):
        assert_no_retired_relevo_conditions(text + "\nPide relevo a 350000.\n")


@pytest.mark.parametrize(
    "reintroduced",
    [
        "AJUSTE INTERINO hasta integrar WOT-2026-369f/387e/232k.",
        "{{FLIGHT_DIR}}/diseno/PROPUESTA_RELEVO_POR_TOKENS_v3_FINAL_20261209_CO289.md",
    ],
)
def test_reintroduced_latido_interim_dependency_fails(reintroduced: str) -> None:
    """WOT-2026-387e: the retired interim rule cannot return to LATIDO."""
    path, blocks, required = RELEVO_RULES["latido"]
    candidate = mutate_once(
        path.read_text(encoding="utf-8"), "Si no, OK.", f"Si no, OK. {reintroduced}"
    )
    with pytest.raises(ValueError, match="retired relevo condition"):
        assert_relevo_is_by_measurement(candidate, blocks, required)


def test_relevo_rule_outside_step_nine_fails_on_real_template() -> None:
    path, blocks, required = RELEVO_RULES["latido"]
    literal = "SIN Fase A ni RELEVO LISTO"
    candidate = mutate_once(path.read_text(encoding="utf-8"), literal, "")
    candidate = mutate_once(candidate, "\n\n10.", f"\n\n10. {literal}.")
    with pytest.raises(ValueError, match=f"relevo rule is missing: {literal}"):
        assert_relevo_is_by_measurement(candidate, blocks, required)


def test_arranque_missing_head_sha_marker_fails_explicitly() -> None:
    text = TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    assert text.count("{{HEAD_SHA}}") == 1
    candidate = text.replace("{{HEAD_SHA}}", "").replace("<HEAD_SHA>", "")
    declared, _used = parse_template(candidate)
    with pytest.raises(ValueError, match="missing required marker: HEAD_SHA"):
        assert_required_markers(TEMPLATE_PATHS[1], declared)


def test_arranque_header_substitution_does_not_duplicate_objetivo() -> None:
    """h-04/h-05: direct substitution replaces the objective exactly once.

    Before: the real ARRANQUE template declares and uses its markers.
    During: render every declared marker, then mutate only the in-memory header
    to restore the objective's double-brace declaration and count both forms.
    After: the real template renders one objective, while the header mutant
    reproduces the historical duplication with two.
    """
    text = TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    declared, _used = parse_template(text)
    values = {name: f"VALOR_{name}" for name in declared}

    rendered = text
    for name, value in values.items():
        rendered = rendered.replace("{{" + name + "}}", value)
    assert rendered.count("VALOR_OBJETIVO_TEXTO") == 1

    mutated = text.replace("<OBJETIVO_TEXTO>", "{{OBJETIVO_TEXTO}}", 1)
    mutated_rendered = mutated
    for name, value in values.items():
        mutated_rendered = mutated_rendered.replace("{{" + name + "}}", value)
    assert mutated_rendered.count("VALOR_OBJETIVO_TEXTO") == 2


def test_latido_missing_motor_root_marker_fails_explicitly() -> None:
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    # D2: cada orden del bloque de tick usa ahora la ruta absoluta del motor.
    assert text.count("{{MOTOR_ROOT}}") == 20
    candidate = text.replace("{{MOTOR_ROOT}}", "")
    declared, _used = parse_template(candidate)
    with pytest.raises(ValueError, match="missing required marker: MOTOR_ROOT"):
        assert_required_markers(TEMPLATE_PATHS[0], declared)


def test_latido_tick_blocks_are_versioned_and_addendum_is_empty_by_default() -> None:
    """D1/D2/D6: fijar bloques, rutas portables y esquema final sin datos."""
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    lines = text.splitlines()

    assert lines[52] == "    <!-- LATIDO_TICK_BLOCK_VERSION: 2 -->"
    coord_open = text.index("<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->")
    coord_end = text.index("<!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->")
    supervisor_open = text.index("<!-- LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->")
    supervisor_end = text.index("<!-- END LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->")
    step_12b = text.index("12b.")
    assert coord_open < coord_end < supervisor_open < supervisor_end < step_12b
    assert "cd {{MOTOR_ROOT}}" not in text
    assert "{{PYTHON}} {{MOTOR_ROOT}}/scripts/" in text
    assert "{{POWERSHELL}} {{MOTOR_ROOT}}/scripts/flight/notify_user.ps1" in text
    assert text.count("--role {{ROL_ROSTER}}") == 2
    assert text.count("ctx_tick.py") == 4
    assert text.count("--role coordinadora") == 1
    assert text.count("--role supervisora") == 3
    coord_block = text[coord_open:coord_end]
    supervisor_block = text[supervisor_open:supervisor_end]
    quota_marker = "{{COMANDO_CUPO_OPCIONAL}}"
    quota_bare = "quota_tick.py --flight-dir {{FLIGHT_DIR}}"
    assert coord_block.count(quota_marker) == 1
    assert supervisor_block.count(quota_marker) == 1
    assert quota_bare not in coord_block
    assert quota_bare not in supervisor_block
    assert coord_block.count("ctx_tick.py") == 2
    assert supervisor_block.count("ctx_tick.py") == 2
    assert coord_block.count("--role coordinadora") == 1
    assert coord_block.count("--role supervisora") == 1
    assert supervisor_block.count("--role supervisora") == 2
    assert "--session-code {{ID_SUPERVISORA}}" in coord_block
    assert "--session-code {{ID_COORDINADORA}}" in supervisor_block
    assert "## Addendum del vuelo" in text
    assert "- fuente:" in text
    assert "- dueno:" in text
    assert "- fecha de alta:" in text
    assert "- caducidad o ticket de promocion:" in text


def test_latido_step_9_mide_contexto_sin_umbral_fijo() -> None:
    """WOT-2026-387e: el relevo vigente es autónomo y se decide por medición."""
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    assert "No existe condición de contexto mínimo" not in text
    assert "el contexto se mide con la orden ctx_tick" in text
    assert "AJUSTE INTERINO" not in text
    assert "PROPUESTA_RELEVO_POR_TOKENS" not in text
    assert "now del tramo mayor o igual que 500000" in text
    assert "PREPARA con now del tramo mayor o igual que 400000" in text
    assert "NO_MEDIDO persistente" in text
    assert "No hay GO, objetivo ni ventana de no-relevo." in text


def test_real_template_role_roster_key_vs_visible_name(tmp_path: Path) -> None:
    """D4/H7: the rendered roster key is checked by the real guard CLI.

    Before: the real LATIDO template and a minimal roster fixture exist.
    During: renders its roster-check order for both canonical keys and the
    visible supervisor name, then runs the real script as a subprocess.
    After: canonical keys pass and ``supervisora`` fails with rc 1.
    """
    roster_path = tmp_path / "flight_roster.json"
    roster_path.write_text(
        json.dumps(
            {
                "active_roles": {
                    "orquestador": {"threadId": "mcp:thread-co"},
                    "supervisor": {"threadId": "mcp:thread-sup"},
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "session_registry.json").write_text(
        json.dumps({"sessions": []}), encoding="utf-8"
    )
    (tmp_path / "roster_changes.jsonl").write_text("", encoding="utf-8")
    template = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    order = next(
        line.strip()
        for line in template.splitlines()
        if "check_roster_matches_acting_thread.py" in line
        and "--role {{ROL_ROSTER}}" in line
    )
    script = (
        Path(__file__).parents[2] / "scripts" / "check_roster_matches_acting_thread.py"
    )
    assert "{{PYTHON}}" in order and "{{MOTOR_ROOT}}" in order

    for role_value, acting_thread, expected_rc in (
        ("orquestador", "mcp:thread-co", 0),
        ("supervisor", "mcp:thread-sup", 0),
        ("supervisora", "mcp:thread-sup", 1),
    ):
        rendered = order
        for marker, value in {
            "{{PYTHON}}": sys.executable,
            "{{MOTOR_ROOT}}": Path(__file__).parents[2].as_posix(),
            "{{FLIGHT_DIR}}": tmp_path.as_posix(),
            "{{HILO_PROPIO}}": acting_thread,
            "{{ROL_ROSTER}}": role_value,
        }.items():
            rendered = rendered.replace(marker, value)
        argv = shlex.split(rendered, posix=False)
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
        )
        assert Path(argv[1]).resolve() == script.resolve()
        assert result.returncode == expected_rc, result.stdout + result.stderr


@pytest.fixture
def fixture_template() -> str:
    return """<!-- Marcadores declarados: {{ROL}} {{ID_PROPIO}} -->
# Plantilla

Identidad: {{ROL}} / {{ID_PROPIO}}
"""


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            "{{ID_PROPIO}} -->",
            "{{ID_PROPIO}} {{FANTASMA}} -->",
            "declared marker is unused",
        ),
        (
            "Identidad: {{ROL}} / {{ID_PROPIO}}",
            "Identidad: {{ROL}} / {{ID_PROPIO}} / {{HUERFANO}}",
            "body marker is undeclared",
        ),
        (
            "# Plantilla",
            "# C:\\Users\\alguien\\plantilla.md",
            "absolute route",
        ),
        (
            "Identidad: {{ROL}} / {{ID_PROPIO}}",
            "Identidad: sin marcadores",
            "template has no markers",
        ),
        (
            "Identidad: {{ROL}} / {{ID_PROPIO}}",
            "Identidad: {{ROL}} / {{rol}}",
            "malformed marker",
        ),
    ],
)
def test_template_negative_mutates_one_unique_fragment(
    fixture_template: str, old: str, new: str, reason: str
) -> None:
    candidate = mutate_once(fixture_template, old, new)
    with pytest.raises(ValueError, match=reason):
        parse_template(candidate)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            "<!-- Marcadores declarados: {{ROL}} {{ID_PROPIO}} -->\n",
            "",
            "template is missing marker header",
        ),
        (
            "<!-- Marcadores declarados: {{ROL}} {{ID_PROPIO}} -->",
            "<!-- Marcadores declarados:  -->",
            "template declares no markers",
        ),
        (
            "<!-- Marcadores declarados: {{ROL}} {{ID_PROPIO}} -->",
            "# prefix\n<!-- Marcadores declarados: {{ROL}} {{ID_PROPIO}} -->",
            "template is missing marker header",
        ),
        (
            "Identidad: {{ROL}} / {{ID_PROPIO}}",
            "Identidad: {{ROL} / {{ID_PROPIO}}",
            "unbalanced marker braces",
        ),
        (
            "# Plantilla",
            "# /Users/alguien/plantilla.md",
            "absolute route",
        ),
        (
            "# Plantilla",
            r"# \\servidor\recurso",
            "absolute route",
        ),
    ],
)
def test_template_structure_negative_mutates_one_unique_fragment(
    fixture_template: str, old: str, new: str, reason: str
) -> None:
    candidate = mutate_once(fixture_template, old, new)
    with pytest.raises(ValueError, match=reason):
        parse_template(candidate)


def test_template_criterion_fragment_fixture_fails_explicitly(
    fixture_template: str,
) -> None:
    candidate = mutate_once(
        fixture_template,
        "# Plantilla",
        "# Plantilla\n\nuna ronda de lentes a la vez",
    )
    with pytest.raises(ValueError, match="criterion fragment copied"):
        assert_no_criterion_fragments(candidate)


def test_p24_fragment_fixture_fails_explicitly(fixture_template: str) -> None:
    candidate = mutate_once(
        fixture_template,
        "# Plantilla",
        "# Plantilla\n\nasienta (settle) todo CO fuera de la terna",
    )
    with pytest.raises(ValueError, match="criterion fragment copied"):
        assert_no_criterion_fragments(candidate)


@pytest.mark.parametrize("fragment", ["conteo esperado", "conteo medido"])
def test_p28_matrix_fragment_fixture_fails_explicitly(
    fixture_template: str, fragment: str
) -> None:
    candidate = mutate_once(fixture_template, "# Plantilla", f"# Plantilla\n{fragment}")
    with pytest.raises(ValueError, match="criterion fragment copied"):
        assert_no_criterion_fragments(candidate)


@pytest.mark.parametrize("fragment", ["como primer paso", "ejecuta el paso K-93"])
def test_p24_first_step_fragment_fixture_fails_explicitly(
    fixture_template: str, fragment: str
) -> None:
    candidate = mutate_once(fixture_template, "# Plantilla", f"# Plantilla\n{fragment}")
    with pytest.raises(ValueError, match="criterion fragment copied"):
        assert_no_criterion_fragments(candidate)


def test_pillar_fixture_without_p28_citation_fails_explicitly(
    fixture_template: str,
) -> None:
    with pytest.raises(ValueError, match="does not cite P28"):
        assert_pillar_cited_with_state(fixture_template, "P28", "RATIFICADA")


def test_pillar_fixture_with_wrong_p28_state_fails_explicitly(
    fixture_template: str,
) -> None:
    candidate = mutate_once(
        fixture_template,
        "Identidad: {{ROL}} / {{ID_PROPIO}}",
        "Aplica P28 (NO RATIFICADA, no vinculante).\n\n"
        "Identidad: {{ROL}} / {{ID_PROPIO}}",
    )
    with pytest.raises(ValueError, match="does not cite P28 with state RATIFICADA"):
        assert_pillar_cited_with_state(candidate, "P28", "RATIFICADA")


def test_latido_missing_p28_citation_fails_on_real_template() -> None:
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    candidate = mutate_once(text, "P28 (RATIFICADA, vinculante) y ", "")
    with pytest.raises(ValueError, match="does not cite P28 with state RATIFICADA"):
        assert_pillar_cited_with_state(candidate, "P28", "RATIFICADA")


def test_arranque_missing_p29_citation_fails_on_real_template() -> None:
    text = TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    candidate = mutate_once(text, "P29 (RATIFICADA, vinculante)", "")
    with pytest.raises(ValueError, match="does not cite P29 with state RATIFICADA"):
        assert_pillar_cited_with_state(candidate, "P29", "RATIFICADA")


@pytest.mark.parametrize(
    "fragment",
    ["puedes lanzar el rotador", "lo lanza la supervisora"],
)
def test_p25_fragment_fixture_fails_explicitly(
    fixture_template: str, fragment: str
) -> None:
    candidate = mutate_once(fixture_template, "# Plantilla", f"# Plantilla\n{fragment}")
    with pytest.raises(ValueError, match="criterion fragment copied"):
        assert_no_criterion_fragments(candidate)


def extract_primera_accion_block(text: str) -> str:
    """Extract ARRANQUE step 3b without accepting evidence from other steps.

    Before: ``text`` is a complete ARRANQUE template with its marker header.
    During: cut the body from the ``3b.`` header up to the next ``4.`` step.
    After: return the raw 3b block, or an empty string when it is absent.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    start = body.find("3b. PRIMERA ACCION tras el ACTIVO:")
    if start < 0:
        return ""
    end = body.find("\n4.", start)
    return body[start:] if end < 0 else body[start:end]


def assert_primera_accion_before_latido(text: str) -> None:
    """Require the imperative first action between ARRANQUE steps 3 and 4.

    Before: ``text`` is a complete ARRANQUE template with its marker header.
    During: locate steps 3, 3b and 4 in the raw body, then normalize the 3b
    block by whitespace and check its three literals.
    After: return silently only when 3b sits strictly between steps 3 and 4 and
    keeps the first-action, before-the-heartbeat and not-a-trigger clauses;
    otherwise raise ``ValueError`` naming the violated invariant.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    start_three = body.find("3. Objetivo propio:")
    start_three_b = body.find("3b. PRIMERA ACCION tras el ACTIVO:")
    start_four = body.find("\n4. Procedimiento de ticket:")
    if min(start_three, start_three_b, start_four) < 0:
        raise ValueError("arranque steps 3, 3b and 4 must all be present")
    if not start_three < start_three_b < start_four:
        raise ValueError("step 3b must sit after step 3 and before step 4")
    normalized = " ".join(extract_primera_accion_block(text).split())
    for literal in (
        "PRIMERA ACCION tras el ACTIVO",
        "ANTES de crear el latido",
        "NO es disparador",
    ):
        if literal not in normalized:
            raise ValueError(f"step 3b is missing literal: {literal}")


def test_real_arranque_primera_accion_before_latido() -> None:
    """Pin the imperative first action between steps 3 and 4 of ARRANQUE."""
    assert_primera_accion_before_latido(TEMPLATE_PATHS[1].read_text(encoding="utf-8"))


def assert_first_steps_order_medicion_accion_latido(text: str) -> None:
    """Require the current first-steps order in ARRANQUE step 5.

    Before: ``text`` is a complete ARRANQUE template with its marker header.
    During: isolate step 5, check the order literal and the P24 citation, then
    reject any retired GO/objective/window condition.
    After: return silently when all hold; otherwise raise ``ValueError``.
    """
    block = extract_block(text, *ARRANQUE_RELEVO_BLOCKS[1])
    required = (
        "medir el estado y tu contexto, primera accion, y despues el latido propio",
        "P24 (RATIFICADA, vinculante)",
    )
    for fragment in required:
        if fragment not in block:
            raise ValueError(f"step 5 is missing element: {fragment}")
    assert_no_retired_relevo_conditions(text, ARRANQUE_RELEVO_BLOCKS)


def test_real_arranque_first_steps_order_medicion_accion_latido() -> None:
    """Pin the declared medicion/accion/latido order in ARRANQUE step 5."""
    assert_first_steps_order_medicion_accion_latido(
        TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    )


ARRANQUE_CANON_PATH = (
    Path(__file__).parents[2]
    / ".agent"
    / "rules"
    / "common"
    / "arranque_coordinadora_agnostica.md"
)
THIRD_LATIDO_CREATION_PROHIBITION = (
    "No se admite una tercera via para crear el latido: queda prohibido copiarlo, "
    "sustituir sus marcadores o ejecutar un guion propio a partir del latido de "
    "otra coordinadora."
)
ARRANQUE_ADDENDUM_FIELDS = (
    "- fuente:",
    "- dueno:",
    "- fecha de alta:",
    "- caducidad o ticket de promocion:",
)


def assert_arranque_canon_latido_protocol(text: str) -> None:
    """Require the canonical predecessor, relevo rule and template-only creation flags.

    Before: ``text`` is the complete ARRANQUE coordinator canon.
    During: count both real renderer flags and require the explicit third-way
        prohibition in the Step 2 and relevo protocol.
    After: return silently only when the protocol is mechanically pinned.
    """
    if text.count("render_latido.py --from-template") != 2:
        raise ValueError("canon must cite --from-template exactly twice")
    if text.count("--parity --latido-file") != 1:
        raise ValueError("canon must cite parity validation exactly once")
    if text.count(THIRD_LATIDO_CREATION_PROHIBITION) != 1:
        raise ValueError("canon is missing the third-way latido prohibition")


def test_arranque_canon_pins_predecessor_and_template_flags() -> None:
    """d-01 positive: the canon names each real creation/validation flag once."""
    assert_arranque_canon_latido_protocol(
        ARRANQUE_CANON_PATH.read_text(encoding="utf-8")
    )


def test_586e_e07_canon_sin_nota_interina_ni_pausa() -> None:
    """The canon omits retired interim notes and queue-pause instructions.

    Before: the canonical ARRANQUE protocol is read from its real path.
    During: normalize whitespace and collect each retired literal in order.
    After: return with no retired note or queue-pause phrase present.
    """
    texto = ARRANQUE_CANON_PATH.read_text(encoding="utf-8")
    texto = " ".join(texto.split())
    restos = [
        literal
        for literal in ("AJUSTE INTERINO", "la cola de pytest se pausa")
        if literal in texto
    ]
    assert restos == [], f"e-07 canon: {restos}"


def test_arranque_canon_does_not_use_arranque_validation_for_predecessor() -> None:
    """d-01 negative: ARRANQUE validation is not predecessor LATIDO parity."""
    text = ARRANQUE_CANON_PATH.read_text(encoding="utf-8")
    predecessor_start = text.index("1. Si existe un predecesor valido")
    predecessor_end = text.index("\n  2. Si no existe", predecessor_start)
    predecessor_block = text[predecessor_start:predecessor_end]
    assert "--arranque-file" not in predecessor_block
    assert "--arranque-file" in text
    assert "ARRANQUE_PLANTILLA.md" in text


def test_arranque_canon_third_way_prohibition_fails_when_mutated() -> None:
    """d-01 mutant A3: removing the real prohibition must fail its assertion."""
    text = ARRANQUE_CANON_PATH.read_text(encoding="utf-8")
    candidate = mutate_once(text, THIRD_LATIDO_CREATION_PROHIBITION, "")
    with pytest.raises(ValueError, match="third-way latido prohibition"):
        assert_arranque_canon_latido_protocol(candidate)


def assert_arranque_has_single_empty_addendum(text: str) -> None:
    """Require the versioned empty ARRANQUE addendum block.

    Before: ``text`` is the complete ARRANQUE template.
    During: count the addendum heading and its four schema fields.
    After: return silently only for one empty-by-default addendum schema.
    """
    assert re.findall(
        r"^[ \t]*##\s+.*addendum.*$", text, re.IGNORECASE | re.MULTILINE
    ) == ["## Addendum del vuelo"]
    for field in ARRANQUE_ADDENDUM_FIELDS:
        assert text.count(field) == 1


def test_real_arranque_has_single_empty_addendum_schema() -> None:
    """d-03 positive: ARRANQUE carries the four-field addendum schema once."""
    assert_arranque_has_single_empty_addendum(
        TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    )


def assert_arranque_step_6b_remits_to_canon(text: str) -> None:
    """Require step 6b to remit without copying LATIDO creation mechanics.

    Before: ``text`` is the complete ARRANQUE template with its marker header.
    During: isolate step 6b and check the canonical Step 2 citation while
    rejecting the renderer and parity flags in the template body.
    After: return silently only when the template delegates the protocol.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    start = body.find("6b.")
    end = body.find("\n7.", start)
    if start < 0 or end < 0:
        raise ValueError("ARRANQUE step 6b boundaries are missing")
    step = body[start:end]
    for literal in (
        "Sigue ENTERO",
        "Paso 2",
        ".agent/rules/common/arranque_coordinadora_agnostica.md",
        "predecesor valido",
        "via prohibida",
    ):
        if literal not in step:
            raise ValueError(f"step 6b is missing remittance: {literal}")
    if "render_latido.py --from-template" in body:
        raise ValueError("ARRANQUE body copies the template creation flag")
    if "--parity --latido-file" in body:
        raise ValueError("ARRANQUE body copies LATIDO parity validation")


def test_real_arranque_step_6b_remits_to_canon_without_copying_flags() -> None:
    """d-03 remittance: step 6b cites Step 2 and keeps its mechanics canonical."""
    assert_arranque_step_6b_remits_to_canon(
        TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    )


def test_arranque_step_6b_undeclared_marker_mutant_fails() -> None:
    """d-03 mutant: an undeclared marker in step 6b is rejected by the parser."""
    text = TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    candidate = mutate_once(text, "via prohibida", "via prohibida {{FANTASMA}}")
    with pytest.raises(ValueError, match="body marker is undeclared"):
        parse_template(candidate)


def test_arranque_step_6b_absolute_route_mutant_fails() -> None:
    """d-03 mutant: an absolute route in step 6b is rejected by the parser."""
    text = TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    candidate = mutate_once(
        text, "Sigue ENTERO", r"Sigue ENTERO C:\workspace\latido.md"
    )
    with pytest.raises(ValueError, match="absolute route"):
        parse_template(candidate)


def test_arranque_canon_declares_validation_boundary_in_prose() -> None:
    """d-04 documentary assertion: ARRANQUE and LATIDO checks are separate."""
    text = ARRANQUE_CANON_PATH.read_text(encoding="utf-8")
    phrase = "La validacion del ARRANQUE es separada de la del LATIDO"
    assert text.count(phrase) == 1
    semantic_boundary_phrase = (
        "`--parity` valida solo la forma del documento: pasos, marcadores, esqueleto y addendum; "
        "no su semántica ni su wiring vivo: sin `--roster-path`, parity-only ejecuta únicamente "
        "`run_parity` y no `run_check`; el wiring vivo comprueba scripts tracked, igualdad con "
        "`HEAD` e intérprete fijado."
    )
    assert text.count(semantic_boundary_phrase) == 1


@pytest.mark.parametrize("pillar", ["P8", "P9"])
def test_real_templates_cite_p8_p9_with_its_real_state(pillar: str) -> None:
    """Require P8 and P9 cited with their real canon state in both templates.

    Before: both real templates and the real canon index exist on disk.
    During: read the pillar state from the canon and demand exactly one
    citation of that pillar with that state in each template body.
    After: return silently for the matching state; otherwise propagate the
    ``ValueError`` from the shared citation helper.
    """
    canon_text = CANON_PATH.read_text(encoding="utf-8")
    state = read_pillar_state(canon_text, pillar)
    for path in TEMPLATE_PATHS:
        assert_pillar_cited_with_state(path.read_text(encoding="utf-8"), pillar, state)


def test_m07_latido_tracks_p2_and_removes_p16() -> None:
    """m-07: LATIDO cites P2 as binding and no longer cites P16."""
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    assert "Aplica P2 (RATIFICADA, vinculante)." in text
    assert "Aplica P2 (NO RATIFICADA, no vinculante)." not in text
    assert "Aplica P16" not in text


def test_mutation_m07_reintroduced_p2_no_ratificada_fails() -> None:
    """mutation: re-introducing P2 as NO RATIFICADA fails m-07."""
    mutated = (
        TEMPLATE_PATHS[0].read_text(encoding="utf-8")
        + "\n   Aplica P2 (NO RATIFICADA, no vinculante)."
    )
    with pytest.raises(AssertionError):
        assert "Aplica P2 (NO RATIFICADA, no vinculante)." not in mutated


def test_mutation_m07_reintroduced_p16_fails() -> None:
    """mutation: re-introducing P16 fails m-07."""
    mutated = (
        TEMPLATE_PATHS[0].read_text(encoding="utf-8")
        + "\n   Aplica P16 (NO RATIFICADA, no vinculante)."
    )
    with pytest.raises(AssertionError):
        assert "Aplica P16" not in mutated


def extract_latido_supervisora_block(text: str) -> str:
    """Extract LATIDO step 12b between steps 12 and 12c.

    Before: ``text`` is a complete LATIDO template with its marker header.
    During: remove the header and locate the 12b block boundaries in the body.
    After: return the raw 12b block, or raise an explanatory ``ValueError``.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    start = body.find("\n12b.")
    if start < 0:
        raise ValueError("LATIDO supervisora block 12b is missing")
    end = body.find("\n12c.", start)
    if end < 0:
        raise ValueError("LATIDO supervisora block has no step 12c boundary")
    return body[start:end]


def extract_latido_consulta_block(text: str) -> str:
    """Extract LATIDO step 12c between its own numbered boundaries.

    Before: ``text`` is a complete LATIDO template with its marker header.
    During: remove the header and locate the 12c block boundaries at steps 12c
    and 13.
    After: return the raw 12c block, or raise an explanatory ``ValueError``.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    start = body.find("\n12c.")
    if start < 0:
        raise ValueError("LATIDO consulta block 12c is missing")
    end = body.find("\n13.", start)
    if end < 0:
        raise ValueError("LATIDO consulta block has no step 13 boundary")
    return body[start:end]


def assert_latido_supervisora_unica_comprobacion(text: str) -> None:
    """Require the single 12b supervisora check in its strict step order.

    Before: ``text`` is a complete LATIDO template with its marker header.
    During: locate steps 12, 12b and 13, then normalize the 12b block and
    check the required timing, operation, and single-check literals.
    After: return silently only for the corrected supervisora block; otherwise
    raise ``ValueError`` naming the violated invariant.
    """
    header = HEADER_RE.search(text)
    if header is None:
        raise ValueError("template is missing marker header")
    body = text[header.end() :]
    pos_twelve = body.find("\n12.")
    pos_twelve_b = body.find("\n12b.")
    pos_thirteen = body.find("\n13.")
    if min(pos_twelve, pos_twelve_b, pos_thirteen) < 0:
        raise ValueError("LATIDO steps 12, 12b and 13 must all be present")
    if not pos_twelve < pos_twelve_b < pos_thirteen:
        raise ValueError("LATIDO step 12b must sit after 12 and before 13")
    normalized = " ".join(extract_latido_supervisora_block(text).split())
    for literal in (
        "12b.",
        "6-7 minutos",
        "una sola",
        "OPERACION de {{ID_COORDINADORA}}",
    ):
        if literal not in normalized:
            raise ValueError(f"LATIDO 12b is missing literal: {literal}")


def test_latido_supervisora_unica_comprobacion() -> None:
    """Pin one timed supervisora check between LATIDO steps 12 and 13.

    Before: the real LATIDO template is present on disk.
    During: read it and validate the 12b ordering and required literals.
    After: the single-check contract is accepted only when all invariants hold.
    """
    assert_latido_supervisora_unica_comprobacion(
        TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    )


def assert_latido_supervisora_escalado(text: str) -> None:
    """Require the one-message escalation clauses in LATIDO step 12b.

    Before: ``text`` is a complete LATIDO template with a valid 12b block.
    During: reuse the strict 12b extractor and normalize its contents.
    After: return silently only when one queued thread message and user notice
    are specified; otherwise raise ``ValueError`` naming the missing literal.
    """
    assert_latido_supervisora_unica_comprobacion(text)
    normalized = " ".join(extract_latido_supervisora_block(text).split())
    for literal in ("un solo mensaje", "t3_thread_send", "usuario"):
        if literal not in normalized:
            raise ValueError(f"LATIDO 12b is missing literal: {literal}")


def test_latido_supervisora_escalado_after_un_mensaje() -> None:
    """Pin one queued escalation followed by notification of the user.

    Before: the real LATIDO template is present on disk.
    During: read it and validate the 12b escalation literals.
    After: the one-message escalation contract is accepted.
    """
    assert_latido_supervisora_escalado(TEMPLATE_PATHS[0].read_text(encoding="utf-8"))


SUPERVISORA_SEMANTIC_PINS = (
    "12b. Solo supervisora",
    "nunca la relevas sola",
    "sin cambiar la cadencia {{CADENCIA_MIN}} ni ningun umbral",
    "Lee la ultima entrada de la OPERACION",
    "a {{HILO_COORDINADORA}} y,",
    "(prefijo `mcp:`, modo queue)",
    "verifica si la primera accion de la cola declarada en el ACK se lanzo",
)


def assert_latido_supervisora_semantic_pin(normalized: str, literal: str) -> None:
    """Require one pinned 12b phrase in the normalized block.

    Before: ``normalized`` is the whitespace-collapsed LATIDO step 12b block and
    ``literal`` is one of the seven separately pinned phrases.
    During: look for exactly that phrase inside the normalized block.
    After: return silently when the pin is present; otherwise raise
    ``ValueError`` naming the missing pin.
    """
    if literal not in normalized:
        raise ValueError(f"LATIDO 12b is missing semantic pin: {literal}")


def assert_latido_supervisora_semantic_pins(normalized: str) -> None:
    """Require the seven semantic pins inside the normalized 12b block.

    Before: ``normalized`` is the whitespace-collapsed LATIDO step 12b block.
    During: check each of the seven pinned phrases with its own single-pin check.
    After: return silently when every pin is present; otherwise raise the
    ``ValueError`` of the first missing pin.
    """
    for literal in SUPERVISORA_SEMANTIC_PINS:
        assert_latido_supervisora_semantic_pin(normalized, literal)


def test_latido_supervisora_semantic_pins() -> None:
    """Pin the seven central 12b phrases on the real LATIDO template.

    Before: the real LATIDO template is present on disk.
    During: extract step 12b, normalize it, and require all seven pins.
    After: the semantic contract is accepted only when every pin is present.
    """
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    normalized = " ".join(extract_latido_supervisora_block(text).split())
    assert_latido_supervisora_semantic_pins(normalized)


@pytest.mark.parametrize("literal", SUPERVISORA_SEMANTIC_PINS)
def test_latido_supervisora_semantic_pins_mutant(literal: str) -> None:
    """Drop one 12b pin from the normalized block and require a named failure.

    Before: the real LATIDO template yields a normalized 12b block.
    During: remove exactly one pinned phrase with :func:`mutate_once`.
    After: the assertion raises ``ValueError`` citing the removed pin.
    """
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    normalized = " ".join(extract_latido_supervisora_block(text).split())
    candidate = mutate_once(normalized, literal, "")
    with pytest.raises(ValueError) as excinfo:
        assert_latido_supervisora_semantic_pin(candidate, literal)
    assert literal in str(excinfo.value)


CONSULTA_SEGUIR_PARAR_FRAGMENT = (
    "consulta a tu supervisora con t3_thread_send a <threadId de "
    "active_roles.supervisor> con CONSULTA_SEGUIR_PARAR: <ultima accion> | "
    "<cola>, y lanza un temporizador en segundo plano de 600 s."
)
CONSULTA_SEMANTIC_PINS = (
    "12c. Solo supervisora: si existe una CONSULTA_SEGUIR_PARAR pendiente, "
    "responde siempre antes que el resto del latido",
    "Lee la ultima entrada de OPERACION_EN_CURSO de {{ID_COORDINADORA}} y su "
    "ultimo mensaje",
    "SEGUIR <paso>",
    "Si decide PARAR, ejecuta `scripts/flight/stop_consult_pause.py --set",
    '--minutos <minutos> --consulta "<motivo>" --acting-thread {{HILO_PROPIO}}',
    "anade `--now <hora>` solo si quieres fijar una hora distinta a la actual",
    "minutos debe ser <=60",
    "minutos, motivo (consulta) y el hilo propio (acting-thread)",
    "{{PYTHON}} scripts/flight/stop_consult_mode.py status --report",
    "modo, filas no_medido, topes y escapes de las ultimas 24h",
    "rc literal",
    "NO MEDIDO",
    "Regla de turno:",
    CONSULTA_SEGUIR_PARAR_FRAGMENT,
    "mensaje final de cualquier sesion nunca solo anuncia un paso",
    "(a) lo ejecuta, (b) declara bloqueo, o (c) pregunta",
    "URGENTE",
    "se registra como escape",
    "despierta a la coordinadora sin respuesta",
    "fichero `stop_consult_pause.json` vigente) cuenta como respuesta valida",
    '"sin respuesta" significa que ni se envio SEGUIR ni se establecio una pausa',
    "dueno=supervisora, momento=24 horas, destinatario=usuario",
    "informe A13 de WOT-2026-215b",
)


def assert_latido_consulta_semantic_pin(normalized: str, literal: str) -> None:
    """Require one independent 12c consultation contract pin.

    Before: ``normalized`` is the whitespace-collapsed LATIDO step 12c block.
    During: check the requested clause independently from the other pins.
    After: return silently when the clause exists; otherwise raise a named
    ``ValueError`` so a one-clause mutant cannot pass.
    """
    if literal not in normalized:
        raise ValueError(f"LATIDO 12c is missing semantic pin: {literal}")


def assert_latido_consulta_semantic_pins(normalized: str) -> None:
    """Require all d-01..d-10 pins inside the normalized 12c block.

    Before: ``normalized`` is a whitespace-collapsed LATIDO step 12c block.
    During: apply one named assertion to every consultation clause, retaining
    separate checks for the two halves of d-06, d-08, and d-09.
    After: return silently only for the complete consultation protocol.
    """
    for literal in CONSULTA_SEMANTIC_PINS:
        assert_latido_consulta_semantic_pin(normalized, literal)


def test_latido_consulta_semantic_pins() -> None:
    """Pin the consultation protocol in LATIDO step 12c.

    Before: the real LATIDO template is present on disk.
    During: extract and normalize 12c, then check each d-01..d-10 clause.
    After: the complete supervisory consultation contract is accepted.
    """
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    normalized = " ".join(extract_latido_consulta_block(text).split())
    assert_latido_consulta_semantic_pins(normalized)


@pytest.mark.parametrize("literal", CONSULTA_SEMANTIC_PINS)
def test_latido_consulta_semantic_pins_mutant(literal: str) -> None:
    """Drop each consultation pin and require its independent failure.

    Before: the real LATIDO template yields a normalized 12c block.
    During: remove exactly one semantic pin with :func:`mutate_once`.
    After: the assertion raises ``ValueError`` naming the removed clause.
    """
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    normalized = " ".join(extract_latido_consulta_block(text).split())
    candidate = mutate_once(normalized, literal, "")
    with pytest.raises(ValueError) as excinfo:
        assert_latido_consulta_semantic_pins(candidate)
    assert literal in str(excinfo.value)


def test_latido_consulta_minutes_limit_mutant() -> None:
    """Removing the pause duration cap must fail the plural pin validator.

    Before: the real LATIDO template contains the operational ``<=60`` cap.
    During: remove only that cap from the normalized consultation block.
    After: the production-path plural validator rejects the candidate.
    """
    text = TEMPLATE_PATHS[0].read_text(encoding="utf-8")
    normalized = " ".join(extract_latido_consulta_block(text).split())
    candidate = mutate_once(normalized, "minutos debe ser <=60, ", "")
    with pytest.raises(ValueError, match="minutos debe ser <=60"):
        assert_latido_consulta_semantic_pins(candidate)


ARRANQUE_STOP_CONSULTA_COMMANDS = (
    "{{PYTHON}} scripts/flight/stop_consult_mode.py status",
    "{{PYTHON}} scripts/flight/stop_consult_mode.py on --mode <vigente>",
)


def assert_arranque_stop_consulta_commands(text: str) -> None:
    """Require both literal stop-consult commands in ARRANQUE step 5b.

    Before: ``text`` is the complete ARRANQUE template.
    During: isolate step 5b and check status and activation commands separately.
    After: return silently only when both d-07 command halves are present.
    """
    start = text.find("\n5b.")
    end = text.find("\n6.", start)
    if start < 0 or end < 0:
        raise ValueError("ARRANQUE step 5b boundaries are missing")
    block = text[start:end]
    for literal in ARRANQUE_STOP_CONSULTA_COMMANDS:
        if literal not in block:
            raise ValueError(f"ARRANQUE 5b is missing literal: {literal}")


def test_arranque_stop_consulta_commands() -> None:
    """Pin the d-07 status and activation commands in ARRANQUE step 5b.

    Before: the real ARRANQUE template is present on disk.
    During: validate the isolated 5b block.
    After: both literal commands are accepted.
    """
    assert_arranque_stop_consulta_commands(
        TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("literal", ARRANQUE_STOP_CONSULTA_COMMANDS)
def test_arranque_stop_consulta_commands_mutant(literal: str) -> None:
    """Remove either d-07 command and require an explicit failure.

    Before: the real ARRANQUE template contains both commands.
    During: mutate one command in a fixture copy.
    After: the isolated 5b contract rejects the missing half.
    """
    text = TEMPLATE_PATHS[1].read_text(encoding="utf-8")
    candidate = mutate_once(text, literal, "")
    with pytest.raises(ValueError):
        assert_arranque_stop_consulta_commands(candidate)


MANIFIESTO_ROLES_PATH = TEMPLATES_DIR / "MANIFIESTO_ARRANQUE_ROLES.md"


def test_m07_templates_cite_views_and_not_full_canon() -> None:
    """m-07: templates do not cite the full canon vuelo_pilares.md, but rather the role views."""
    for tpath in TEMPLATES_DIR.glob("*.md"):
        text = tpath.read_text(encoding="utf-8")
        assert ".agent/rules/common/vuelo_pilares.md" not in text, (
            f"{tpath.name} still cites full canon"
        )

    manifiesto = MANIFIESTO_ROLES_PATH.read_text(encoding="utf-8")
    assert "prompts/vuelo_pilares_views/vista_CO.md" in manifiesto
    assert "prompts/vuelo_pilares_views/vista_TR.md" in manifiesto
    assert "prompts/vuelo_pilares_views/vista_IM.md" in manifiesto
    assert (
        "| carril de la ficha | <motor>/prompts/vuelo_pilares_views/vista_TR.md | "
        "Pilar del carril (P42): toda ficha nueva o revalidada declara carril "
        "(L, E, E-r o D) con la tabla L1-L10 medida; se comprueba con python "
        "<motor>/scripts/check_backlog_admission.py --check-ficha <ficha> (rc 0). |"
        in manifiesto
    )


def test_mutation_m07_reintroducing_canon_citation_fails() -> None:
    """Mutant m-07: restoring full canon citation in MANIFIESTO_ARRANQUE_ROLES.md fails."""
    content = MANIFIESTO_ROLES_PATH.read_text(encoding="utf-8")
    mutated = content.replace(
        "prompts/vuelo_pilares_views/vista_CO.md",
        ".agent/rules/common/vuelo_pilares.md",
    )
    with pytest.raises(AssertionError):
        assert ".agent/rules/common/vuelo_pilares.md" not in mutated


# WOT-2026-283a: versioned TR brief template (BRIEF_TR_PLANTILLA.md).
#
# This template is validated with the shared ``parse_template`` marker
# contract (same syntax as HANDOFF_PLANTILLA.md), but it is deliberately kept
# OUT of ``TEMPLATE_PATHS``: that tuple drives the LATIDO/ARRANQUE-specific
# pillar-citation and relevo invariants (P8/P9/P28/P29, "LAS TRES condiciones"
# relevo block), which do not apply to a TR dispatch brief. Its own
# invariants live below, on their own path constant.

BRIEF_TR_TEMPLATE_PATH = TEMPLATES_DIR / "BRIEF_TR_PLANTILLA.md"
BRIEF_TR_DOC_TEMPLATE_PATH = TEMPLATES_DIR / "BRIEF_TR_DOC_PLANTILLA.md"
BRIEF_TR_REQUIRED_MARKERS: frozenset[str] = frozenset({"BASE_MEDIDA", "ID_LIBRE"})
FROZEN_BASE_HASH_RE = re.compile(r"`[0-9a-f]{7,40}`")
FROZEN_TICKET_ID_RE = re.compile(r"WOT-2026-\d{3}")
BRIEF_TR_SAMPLE_VALUES: dict[str, str] = {
    "VUELO_ID": "vuelo-00000000z",
    "TR_CODIGO": "999",
    "TR_TITULO": "ejemplo de instancia",
    "CO_CODIGO": "CO-999",
    "CO_THREAD_ID": "mcp:launch:deadbeef",
    "MOTOR_ROOT": "<motor>",
    "DESTINO_ROOT": "<destino>",
    "FLIGHT_DIR": "<flight>",
    "PYTHON": "<python>",
    "FECHA_EMISION": "2026-12-10",
    "RAMA_TR": "triaje/tr999-20261210",
    "BASE_MEDIDA": "abc12345",
    "CORTE_MINUTOS": "90",
    "ID_LIBRE": "WOT-2026-999",
    "IDS_OCUPADOS": "990-998",
    "DATOS_DE_PARTIDA": "ejemplo de dato medido hoy",
    "INSTRUCCION_ENTREGA": "ejemplo de instruccion de entrega",
}


def assert_no_frozen_id_or_base_literal(body: str) -> None:
    """a8-02: reject a committed git-sha or ticket-id literal outside markers.

    Before: ``body`` is a BRIEF_TR_PLANTILLA.md body, after its marker header.
    During: scan for a backtick-wrapped hex token (a frozen BASE sha, the
    ``**BASE**: `92defacd` `` shape real briefs repeat) and for a literal
    ``WOT-2026-NNN`` ticket id (a frozen free-id range, the
    "a partir de WOT-2026-276" shape real briefs repeat) -- the two literals
    that caused the drift this template fixes (FICHA WOT-2026-283a s.1).
    After: return silently when neither literal is present; otherwise raise
    ``ValueError`` naming the violated invariant.
    """
    if FROZEN_BASE_HASH_RE.search(body):
        raise ValueError("template contains a frozen BASE hash literal")
    if FROZEN_TICKET_ID_RE.search(body):
        raise ValueError("template contains a frozen ticket-id literal")


def render_brief_tr_plantilla(text: str, values: dict[str, str]) -> str:
    """Substitute every ``{{MARKER}}`` in ``text`` with its value from ``values``.

    Before: ``text`` is the complete BRIEF_TR_PLANTILLA.md content and
    ``values`` maps marker name to replacement string.
    During: replace each ``{{marker}}`` occurrence literally, one marker at a
    time.
    After: return the rendered text; any marker absent from ``values`` is left
    unsubstituted, so an incomplete mapping is visible in the result.
    """
    rendered = text
    for marker, value in values.items():
        rendered = rendered.replace("{{" + marker + "}}", value)
    return rendered


def test_brief_tr_plantilla_exists_with_complete_marker_contract() -> None:
    """a8-01/a8-02: the template exists and declares>=3 markers, used=declared."""
    text = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    declared, used = parse_template(text)
    assert declared == used
    assert len(declared) >= 3
    assert declared >= BRIEF_TR_REQUIRED_MARKERS


def test_brief_tr_plantilla_is_not_confused_with_brief_tr_doc_plantilla() -> None:
    """a8-01 control positivo: BRIEF_TR_DOC_PLANTILLA.md uses a distinct contract.

    TR-DOC uses a frontmatter (``role``/``route_kind``) header, not the
    ``<!-- Marcadores declarados -->`` marker header BRIEF_TR_PLANTILLA.md
    uses; the two templates cannot be mistaken for one another by shape.
    """
    doc_text = BRIEF_TR_DOC_TEMPLATE_PATH.read_text(encoding="utf-8")
    brief_text = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert HEADER_RE.search(brief_text) is not None
    assert HEADER_RE.search(doc_text) is None


def test_brief_tr_plantilla_has_no_frozen_id_or_base_literal() -> None:
    """a8-02: the real template declares BASE/id by marker, never frozen."""
    text = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    header = HEADER_RE.search(text)
    assert header is not None
    assert_no_frozen_id_or_base_literal(text[header.end() :])


@pytest.mark.parametrize(
    ("fragment", "reason"),
    [
        ("**BASE**: `76c44587`", "frozen BASE hash"),
        ("IDs nuevos: libres a partir de WOT-2026-276", "frozen ticket-id"),
    ],
)
def test_mutation_brief_tr_plantilla_frozen_literal_is_caught(
    fragment: str, reason: str
) -> None:
    """a8-02 control positivo: re-introducing either frozen literal fails."""
    text = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    header = HEADER_RE.search(text)
    assert header is not None
    mutated = text[header.end() :] + "\n" + fragment
    with pytest.raises(ValueError, match=reason):
        assert_no_frozen_id_or_base_literal(mutated)


def test_brief_tr_plantilla_rendered_with_concrete_values_keeps_format() -> None:
    """a8-02 control positivo: a brief generated with concrete values keeps format."""
    text = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    declared, _used = parse_template(text)
    assert set(BRIEF_TR_SAMPLE_VALUES) == declared
    rendered = render_brief_tr_plantilla(text, BRIEF_TR_SAMPLE_VALUES)
    assert "{{" not in rendered and "}}" not in rendered
    assert "# BRIEF TR-999 - ejemplo de instancia" in rendered
    assert "**Vuelo**: vuelo-00000000z." in rendered
    assert "**BASE**: `abc12345`" in rendered
    assert "IDs nuevos: libres a partir de WOT-2026-999" in rendered


def test_mutation_brief_tr_plantilla_incomplete_render_is_caught() -> None:
    """Mutant: omitting one marker value leaves it unrendered, and that is visible."""
    text = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    partial_values = dict(BRIEF_TR_SAMPLE_VALUES)
    del partial_values["BASE_MEDIDA"]
    rendered = render_brief_tr_plantilla(text, partial_values)
    with pytest.raises(AssertionError):
        assert "{{" not in rendered


def test_manifiesto_references_brief_tr_plantilla_distinct_from_tr_doc() -> None:
    """a8-03: the manifiesto references the canonical template, separate from TR-DOC."""
    manifiesto = MANIFIESTO_ROLES_PATH.read_text(encoding="utf-8")
    assert "prompts/vuelo_pilares_templates/BRIEF_TR_PLANTILLA.md" in manifiesto
    assert "distinta de `BRIEF_TR_DOC_PLANTILLA.md`" in manifiesto


def test_mutation_manifiesto_dropping_brief_tr_plantilla_distinction_fails() -> None:
    """a8-03 control positivo: dropping the TR-DOC distinction note fails."""
    manifiesto = MANIFIESTO_ROLES_PATH.read_text(encoding="utf-8")
    mutated = manifiesto.replace("distinta de `BRIEF_TR_DOC_PLANTILLA.md`", "")
    with pytest.raises(AssertionError):
        assert "distinta de `BRIEF_TR_DOC_PLANTILLA.md`" in mutated


def find_flight_instance_briefs(root: Path) -> list[Path]:
    """a8-04: locate any dated, per-flight TR brief instance under ``root``.

    Before: ``root`` is a directory tree to scan.
    During: match the filename shape real flight instances use
    (``BRIEF_TR<...>_<8-digit-date>.md``, e.g. ``BRIEF_TR352_..._20261207.md``),
    excluding the versioned template directory itself.
    After: return every match; an empty list proves the tree holds no
    historical per-flight instance that a repo_motor-only change could
    regenerate or edit (FICHA WOT-2026-283a s.3 "No regenerar entregas
    pasadas").
    """
    pattern = re.compile(r"^BRIEF_TR.*_\d{8}\.md$")
    # Prune ephemeral, untracked trees: the per-session pytest sandbox (it can
    # hold dangling junctions that make ``rglob`` raise FileNotFoundError) and
    # the gitignored runtime scratch. ``onerror`` keeps a vanished dir from
    # aborting the scan.
    pruned = {
        ".git",
        ".venv",
        "__pycache__",
        ("tests", "sandbox"),
        (".agent", "runtime"),
    }
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _exc: None):
        here = Path(dirpath)
        rel = here.relative_to(root).parts
        dirnames[:] = [
            d for d in dirnames if d not in pruned and (*rel, d)[-2:] not in pruned
        ]
        if "vuelo_pilares_templates" in here.parts:
            continue
        found.extend(here / f for f in filenames if pattern.match(f))
    return found


def test_repo_motor_holds_no_historical_flight_brief_instance() -> None:
    """a8-04: repo_motor never holds a past per-flight TR brief instance."""
    motor_root = Path(__file__).parents[2]
    assert find_flight_instance_briefs(motor_root) == []


def test_mutation_a_landed_flight_brief_instance_is_caught(tmp_path: Path) -> None:
    """a8-04 control positivo: a historical instance landing here is detected."""
    (tmp_path / "BRIEF_TR999_ejemplo_20261210.md").write_text("x", encoding="utf-8")
    assert find_flight_instance_briefs(tmp_path) != []


# WOT-2026-232j: versioned IM dispatch brief template.
BRIEF_IM_TEMPLATE_PATH = TEMPLATES_DIR / "BRIEF_IM_PLANTILLA.md"
BRIEF_IM_REQUIRED_MARKERS: frozenset[str] = frozenset(
    {"TICKET", "BASE_MOTOR", "FLT", "LENTES", "FICHA_SHA12", "CO"}
)
BRIEF_IM_SAMPLE_VALUES: dict[str, str] = {
    "TICKET": "ticket-ejemplo",
    "BASE_MOTOR": "base-ejemplo",
    "FLT": "- prompts/ejemplo.md",
    "LENTES": "qwen4 y deepseek",
    "FICHA_SHA12": "ficha-ejemplo",
    "CO": "CO-ejemplo (mcp:ejemplo, queue)",
}


def test_brief_im_plantilla_exists_with_complete_marker_contract() -> None:
    """a-01/a-02: the IM template declares and uses exactly six markers."""
    text = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    declared, used = parse_template(text)
    assert declared == used == BRIEF_IM_REQUIRED_MARKERS
    assert text.startswith(
        "<!-- Marcadores declarados: {{TICKET}} {{BASE_MOTOR}} {{FLT}} "
        "{{LENTES}} {{FICHA_SHA12}} {{CO}} -->"
    )


def test_brief_im_plantilla_is_portable_and_remits_to_x09() -> None:
    """a-02/a-04: the IM template stays portable and delegates protocol rules."""
    text = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    header = HEADER_RE.search(text)
    assert header is not None
    body = text[header.end() :]
    assert "X-09" in body
    assert ".agent/rules/common/vuelo_pilares.md" not in body
    assert_no_frozen_id_or_base_literal(body)


def test_brief_im_plantilla_rendered_with_concrete_values_keeps_format() -> None:
    """a-03: a complete value map renders every IM marker."""
    text = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    rendered = render_brief_tr_plantilla(text, BRIEF_IM_SAMPLE_VALUES)
    assert "{{" not in rendered and "}}" not in rendered
    assert "# Brief IM - ticket-ejemplo" in rendered
    assert "base-ejemplo" in rendered
    assert "- prompts/ejemplo.md" in rendered


def test_mutation_brief_im_plantilla_incomplete_render_is_visible() -> None:
    """a-03 control positive: an incomplete map leaves its marker visible."""
    text = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    partial_values = dict(BRIEF_IM_SAMPLE_VALUES)
    del partial_values["FICHA_SHA12"]
    rendered = render_brief_tr_plantilla(text, partial_values)
    assert "{{FICHA_SHA12}}" in rendered


@pytest.mark.parametrize("mutation", ["remove_body_marker", "add_orphan_marker"])
def test_mutation_brief_im_plantilla_marker_contract_fails(mutation: str) -> None:
    """a-01 control positive: missing or undeclared markers are rejected."""
    text = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    if mutation == "remove_body_marker":
        header, body = text.split("\n\n", 1)
        mutated = header + "\n\n" + body.replace("{{CO}}", "CO")
    else:
        mutated = text.replace("{{CO}}", "{{OTRO}}", 1)
    with pytest.raises(ValueError):
        parse_template(mutated)


def test_manifiesto_references_brief_im_plantilla() -> None:
    """a-05: the role manifest points to the canonical IM template."""
    manifiesto = MANIFIESTO_ROLES_PATH.read_text(encoding="utf-8")
    assert "prompts/vuelo_pilares_templates/BRIEF_IM_PLANTILLA.md" in manifiesto


def test_mutation_manifiesto_dropping_brief_im_reference_fails() -> None:
    """a-05 control positive: removing the IM reference is observable."""
    manifiesto = MANIFIESTO_ROLES_PATH.read_text(encoding="utf-8")
    mutated = manifiesto.replace(
        "prompts/vuelo_pilares_templates/BRIEF_IM_PLANTILLA.md", ""
    )
    with pytest.raises(AssertionError):
        assert "prompts/vuelo_pilares_templates/BRIEF_IM_PLANTILLA.md" in mutated


def _assert_cell_roles_and_canon(text: str, roles: tuple[str, ...]) -> None:
    """Validate the role declaration and its single source of truth citation."""
    for role in roles:
        assert role in text
    assert "docs/protocol/sistema_agnostico_celdas_y_lentes.md" in text
    assert "sección 8.1" in text
    assert "modelo" in text and "fuente única" in text


def test_brief_im_y_tr_declaran_roles() -> None:
    """m3-01: each cell brief declares posts without freezing a model."""
    im = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    tr = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    _assert_cell_roles_and_canon(im, ("quien escribe", "quien revisa", "quien dirige"))
    _assert_cell_roles_and_canon(tr, ("triador", "escritor", "revisor"))
    assert "no congela ningún nombre de modelo" in im
    assert "no congela ningún nombre de modelo" in tr

    mutated = im.replace("quien escribe (Builder)", "quien ocupa el puesto", 1)
    with pytest.raises(AssertionError):
        _assert_cell_roles_and_canon(
            mutated, ("quien escribe", "quien revisa", "quien dirige")
        )


def _assert_template_rules_cite_canon_and_scope(text: str, view: str) -> None:
    """Validate only the two m3-02 rules absorbed into a brief template."""
    assert "scripts/run_pytest_safe.py --level unit" in text
    assert "AGENTS.md`" in text
    assert '"Comandos principales", bullet Tests' in text
    assert ".agent/rules/common/comandos_tests_runner_detail.md" in text
    assert "no se usa\n`python -m pytest` directo" in text
    assert "P18 (RATIFICADA)" in text
    assert f"prompts/vuelo_pilares_views/{view}" in text
    assert "NUNCA --level all" not in text


def test_reglas_de_plantilla_citan_canon_y_ambito() -> None:
    """m3-02: absorbed execution rules retain citations and bounded scope."""
    im = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    tr = BRIEF_TR_TEMPLATE_PATH.read_text(encoding="utf-8")
    _assert_template_rules_cite_canon_and_scope(im, "vista_IM.md")
    _assert_template_rules_cite_canon_and_scope(tr, "vista_TR.md")

    mutated = im.replace("P18 (RATIFICADA)", "P18", 1)
    with pytest.raises(AssertionError):
        _assert_template_rules_cite_canon_and_scope(mutated, "vista_IM.md")


def test_encargos_hijos_remiten_al_contrato() -> None:
    """m3-03: short child assignments delegate Builder/Revisor rules."""
    path = (
        Path(__file__).parents[2] / "prompts" / "_shared" / "encargo_corto_template.md"
    )
    text = path.read_text(encoding="utf-8")
    assert "ROL DESTINATARIO:" in text
    assert "prompts/builder_invocation_contract.md" in text
    assert "sin duplicar aquí su prosa normativa" in text

    mutated = text.replace(
        "prompts/builder_invocation_contract.md", "contrato-hijo.md", 1
    )
    with pytest.raises(AssertionError):
        assert "prompts/builder_invocation_contract.md" in mutated


def _assert_ctx_tick_thread_ids(text: str) -> None:
    """Require the four role-block context measurements to identify their thread."""
    orders = [line for line in text.splitlines() if "ctx_tick.py" in line]
    assert len(orders) == 4
    expected = (
        "--thread-id {{HILO_PROPIO}}",
        "--thread-id {{HILO_SUPERVISORA}}",
        "--thread-id {{HILO_COORDINADORA}}",
        "--thread-id {{HILO_PROPIO}}",
    )
    actual = tuple(
        match.group(0) if match else None
        for order in orders
        for match in [re.search(r"--thread-id \S+", order)]
    )
    assert actual == expected


def test_latido_ordenes_ctx_tick_pasan_thread_id() -> None:
    """m3-04: every ctx_tick command uses the measured actor's thread marker."""
    path = TEMPLATES_DIR / "LATIDO_PLANTILLA.md"
    text = path.read_text(encoding="utf-8")
    _assert_ctx_tick_thread_ids(text)

    mutated = text.replace(" --thread-id {{HILO_SUPERVISORA}}", "", 1)
    with pytest.raises(AssertionError):
        _assert_ctx_tick_thread_ids(mutated)


def test_599b_template_roles_and_protocol() -> None:
    """Before: se carga la plantilla y la norma actuales. During: comprueba roles y relevo. After: contrato presente."""
    text = (TEMPLATES_DIR / "LATIDO_PLANTILLA.md").read_text(encoding="utf-8")
    assert text.count("--role coordinadora") == 1
    assert text.count("--role supervisora") == 3
    assert "tick_latido.py" in text
    assert "--session-code {{ID_SUPERVISORA}} --role supervisora" in text


def test_599b_arranque_protocol_has_two_render_citations() -> None:
    """Before: se carga el canon de arranque. During: cuenta el renderer en paso 2 y relevo. After: son dos."""
    text = ARRANQUE_CANON_PATH.read_text(encoding="utf-8")
    assert text.count("render_latido.py --from-template") == 2
    assert "ACTIVIDAD: A-02 | programar y deshabilitar el latido | TIPIFICADA" in text


BRIEF_IM_PRUEBAS_PARAGRAPH = """Si el ticket lleva pruebas, el encargo de pruebas al Builder trae una lista cerrada: cada caso
con el nombre exacto de su prueba, la situación de partida, el valor esperado y su rotura, que
es el cambio en el código que lo pone rojo. Una rotura puede valer para varios casos; el caso
que no la tenga lleva escrito el motivo. Con la lista van tres guiones de la IM, que el Builder
ejecuta y no edita: el primero cuenta pruebas y casos por nombre; el segundo los llama sin
pytest, con las fixtures automáticas del fichero y con el temporal que pone
`tests/conftest.py` (`SESSION_RUNTIME_ROOT`, en `tempfile.tempdir`, `TEMP`, `TMP` y `TMPDIR`), no
con el de Windows: es más largo, y con el otro sale verde lo que en pytest es rojo; el tercero
aplica cada rotura en una copia, da rc 0 solo si
cada caso cae con la suya y nombra aparte los que no tienen rotura. Si el encargo prohíbe
pytest, dice que esos tres guiones sí se ejecutan. No vale el caso que no comprueba un
resultado del código: `assert True`, `callable(...)`, un `is not None` a secas o comparar un
valor que escribe la propia prueba. El Builder acaba cuando los tres dan rc 0 y pega la última
línea de cada uno; si no lo consigue, para y dice qué falta. La IM los repite sobre la entrega
antes de leerla. Que todas las roturas se detecten no basta: tiene que caer cada caso. Nada de
esto sustituye a la tanda con pytest de la entrega. Rige además
`prompts/builder_invocation_contract.md`, sección 2."""


def assert_brief_im_pruebas_paragraph(text: str) -> None:
    """WOT-2026-232x x-01/x-02: validate the closed test paragraph and placement.

    Before: receive candidate IM template text.
    During: collapse whitespace, count the literal paragraph, and locate its anchors.
    After: return only when it occurs once and remains between the anchors.
    """
    normalized = " ".join(text.split())
    paragraph = " ".join(BRIEF_IM_PRUEBAS_PARAGRAPH.split())
    assert normalized.count(paragraph) == 1
    start = normalized.index("Las pruebas focales se ejecutan")
    position = normalized.index(paragraph)
    end = normalized.index("La tanda de la entrega")
    assert start < position < end


def test_232x_x01_parrafo_una_vez_y_en_su_sitio() -> None:
    """WOT-2026-232x x-01: validate the paragraph in the real template.

    Before: load the real IM template.
    During: validate the paragraph's count and placement.
    After: finish only when the real template passes the paragraph helper.
    """
    text = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert_brief_im_pruebas_paragraph(text)


@pytest.mark.parametrize(
    "mutation", ["sin_parrafo", "frase_quitada", "movido_tras_la_tanda"]
)
def test_232x_x02_texto_alterado_se_ve(mutation: str) -> None:
    """WOT-2026-232x x-02: verify each altered paragraph is detected.

    Before: load the real template and construct the selected in-memory mutation.
    During: verify the real text passes and the altered text fails the helper.
    After: finish only when the selected mutation raises AssertionError.
    """
    real = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    if mutation == "sin_parrafo":
        altered = mutate_once(real, BRIEF_IM_PRUEBAS_PARAGRAPH, "")
    elif mutation == "frase_quitada":
        altered = mutate_once(real, "tiene que caer cada caso", "")
    else:
        altered = mutate_once(real, BRIEF_IM_PRUEBAS_PARAGRAPH, "")
        altered = mutate_once(
            altered,
            "Antes de cada commit",
            BRIEF_IM_PRUEBAS_PARAGRAPH + "\n\nAntes de cada commit",
        )
        assert (
            " ".join(altered.split()).count(
                " ".join(BRIEF_IM_PRUEBAS_PARAGRAPH.split())
            )
            == 1
        )
    assert altered != real
    assert_brief_im_pruebas_paragraph(real)
    with pytest.raises(AssertionError):
        assert_brief_im_pruebas_paragraph(altered)


def test_232x_x03_brief_rendido_conserva_el_parrafo() -> None:
    """WOT-2026-232x x-03: verify rendering preserves the paragraph.

    Before: load the template and its sample rendering values.
    During: render the brief and validate markers and paragraph placement.
    After: finish only when the rendered brief has no markers and passes the helper.
    """
    text = BRIEF_IM_TEMPLATE_PATH.read_text(encoding="utf-8")
    rendered = render_brief_tr_plantilla(text, BRIEF_IM_SAMPLE_VALUES)
    assert "{{" not in rendered and "}}" not in rendered
    assert_brief_im_pruebas_paragraph(rendered)
