"""Before: define the closed prose-threshold universe and its scanner.

During: exercise every rule, the real baseline anchors, and a per-file mutant.

After: keep warnings from being mistaken for the validate exit-code gate.
"""

import re
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
"""Before: resolve paths from the repository containing this test.

During: provide the root for every closed-universe read.

After: keep scans independent from the process current directory.
"""

UNIVERSE = (
    "prompts/orchestrator_launch_builder.md",
    "prompts/orchestrator_pipeline.md",
    "prompts/manager_review.md",
    "skills/builder-run-quality-gates/SKILL.md",
    "skills/orchestrate-pipeline/SKILL.md",
    "skills/test-audit/SKILL.md",
    "skills/adopt-existing-project/SKILL.md",
    "skills/test-audit/references/edit-shape.md",
    "prompts/orchestrator_destination_batch.md",
)
"""Before: enumerate the nine normative files in the closed universe.

During: parameterize the static scan over exactly these relative paths.

After: make an omitted normative file fail the existence and coverage checks.
"""

RULES = {
    "A": r"0\s*(?:errors?|errores?)\s*(?:/|,|y|\s)+0\s*(?:warnings?|avisos?)",
    "B": r"\b0/0\b",
    "C": r"\b0\s+(?:warnings?|avisos?)\b",
    "D": r"warnings\s*[:=]\s*\{\s*\}",
    "E": r"errors\s*=\s*0\s+warnings\s*=\s*0",
    "F": r"warnings\s*=\s*0",
    "G": r"\berrors?\s+o\s+warnings?\b|\berrores?\s+o\s+warnings?\b",
}
"""Before: preserve the seven case-insensitive census rules A through G.

During: let scan_text apply each expression independently to each line.

After: keep the normative threshold vocabulary explicit and reviewable.
"""

PREFIJOS = (
    "   `Reporte .agent/runtime/compare/<archivo>.md creado. Validate: exit code 0, 0 errors, 0 warnings.`",
    "La validacion del `repo_destino` debe cerrar en `0 errors` y `0 warnings`.",
    " - `validate --json` devuelve 0 errores y 0 warnings.",
    "`validate 0/0`, `mark-ready` con eventos reales y `manager-approve` cuando",
    "  a ejecutar `validate --json` hasta 0 errores / 0 warnings. No escribir eventos",
    " - `errors: 0` y `warnings: {}` (objeto vacio): Builder puede arrancar.",
    "- Si hay errors o warnings: **PIPELINE_BLOCKED**. El plan necesita correccion",
    "El enforcement runtime (bloqueo mecanico en launcher/supervisor si validate != 0/0)",
    " - validate devuelve 0 errores y, para cierre normal, 0 warnings;",
    "  `scripts/reconcile_ticket.py` y nueva validacion 0/0;",
    "archivado este en `0 errors / 0 warnings`.",
    "| 0 | validate 0/0 y estado publicable | publicar |",
    "| 2 | validate 0/0 pero STATUS=APPROVED (pre-Builder) | esperar a READY_FOR_REVIEW/COMPLETED |",
    " - `READY_FOR_REVIEW` y `COMPLETED` son publicables si validate da 0/0.",
    " - `validate --json` devuelve 0 errores y, para cierre normal, 0 warnings;",
    "  `scripts/reconcile_ticket.py` y revalida hasta 0/0; no fabriques eventos de",
    "| Validate repo_destino | si/no | 0/0 o detalle |",
    "handoff - suite canónica con `tested_commit_sha == HEAD`, `validate` 0/0, y los",
    "  reconciliarlo con `scripts/reconcile_ticket.py` y revalidar 0/0; no escribir",
)
"""Before: store the nineteen baseline lines that produced the positive census.

During: anchor the expected count and participating rule names in a control test.

After: detect drift in the scanner or in the copied baseline evidence.
"""


def scan_text(text):
    """Before: receive UTF-8 text from one normative file or fixture.

    During: return one tuple for every rule match on every split line.

    After: expose line number, rule name, and stripped source text to tests.
    """
    hits = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in RULES.items():
            hits.extend(
                (line_number, rule_name, line.strip())
                for _match in re.finditer(pattern, line, flags=re.I)
            )
    return hits


def test_universo_cerrado_y_existente():
    """Before: inspect the declared normative universe.

    During: verify cardinality, uniqueness, existence, and the four 059ab files.

    After: fail closed when a watched surface is absent or omitted.
    """
    assert len(UNIVERSE) == 9
    assert len(set(UNIVERSE)) == 9
    missing = [rel for rel in UNIVERSE if not (REPO_ROOT / rel).is_file()]
    if missing:
        pytest.fail(f"Faltan rutas del universo normativo: {missing}")
    assert {
        "skills/test-audit/SKILL.md",
        "skills/adopt-existing-project/SKILL.md",
        "skills/test-audit/references/edit-shape.md",
        "prompts/orchestrator_destination_batch.md",
    } <= set(UNIVERSE)


@pytest.mark.parametrize("rel", UNIVERSE)
def test_fichero_sin_prosa_de_umbral(rel):
    """Before: load one file from the closed universe.

    During: scan its current UTF-8 content with every A-G expression.

    After: require zero residual warning-threshold prose.
    """
    assert scan_text((REPO_ROOT / rel).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("regla", "muestra"),
    (
        ("A", "0 errors / 0 warnings"),
        ("B", "validate 0/0"),
        ("C", "0 warnings"),
        ("D", "warnings: {}"),
        ("E", "errors=0 warnings=0"),
        ("F", "warnings=0"),
        ("G", "Si hay errors o warnings"),
    ),
)
def test_regla_detecta_positivo_y_limpia_negativo(regla, muestra):
    """Before: select one positive sample for the requested rule.

    During: verify the positive matches and the clean validate sentence does not.

    After: retain a real control for each of the seven scanner expressions.
    """
    assert any(hit[1] == regla for hit in scan_text(muestra))
    assert scan_text("validate 0 errors.") == []


def test_control_positivo_anclas_reales():
    """Before: use the nineteen baseline lines as positive scanner anchors.

    During: count all rule matches and collect their rule names.

    After: require the measured 23 hits and the expected participating rules.
    """
    hits = [hit for text in PREFIJOS for hit in scan_text(text)]
    assert len(PREFIJOS) == 19
    assert len(hits) == 23
    assert {rule for _line, rule, _source in hits} == {"A", "B", "C", "D", "G"}


@pytest.mark.parametrize("rel", UNIVERSE)
def test_mutante_por_fichero_muere(rel):
    """Before: load one currently clean normative file.

    During: append a synthetic `validate 0/0` mutant and scan it.

    After: prove every parametrized file is protected by the static barrier.
    """
    content = (REPO_ROOT / rel).read_text(encoding="utf-8") + "\n`validate 0/0`\n"
    assert scan_text(content)
