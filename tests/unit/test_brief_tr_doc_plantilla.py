"""Contract and mutation tests for the TR-DOC flight brief template.

Before: the versioned TR-DOC template is present and contains its closed
marker list, read-only surface table, fixed-shape tables, and sidecar examples.
During: instantiate the template, parse each fixed-shape section, exercise the
real help and sidecar validators, and apply isolated copy mutations.
After: the production template satisfies the complete WOT-2026-220b contract;
each listed control mutation turns at least one assertion red.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


REPO_ROOT = Path(__file__).parents[2]
TEMPLATE_PATH = (
    REPO_ROOT / "prompts" / "vuelo_pilares_templates" / ("BRIEF_TR_DOC_PLANTILLA.md")
)
ADVERSARIAL_VALIDATOR = REPO_ROOT / "scripts" / "check_closure_adversarial_pass.py"
MARKER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
SCRIPT_RE = re.compile(r"scripts/[A-Za-z0-9_./-]+\.py")
FLAG_RE = re.compile(r"--[A-Za-z0-9-]+")

EXPECTED_MARKERS = frozenset(
    {
        "{{FECHA}}",
        "{{VUELO}}",
        "{{PIPELINE_ID}}",
        "{{LISTA_TICKETS_CERRADOS_DEL_PIPELINE}}",
        "{{COORDINADORA_EMISORA}}",
        "{{COORDINADORA}}",
        "{{SUPERVISORA}}",
        "{{TR_ID}}",
        "{{BACKEND_TRIADOR}}",
        "{{MODELO_TRIADOR}}",
        "{{EFFORT}}",
        "{{BACKEND_REVISOR}}",
        "{{MODELO_REVISOR}}",
        "{{LENTE_1}}",
        "{{LENTE_2}}",
        "{{WORKTREE_PATH}}",
        "{{RAMA}}",
        "{{MOTOR_BASE_SHA}}",
        "{{MOTOR_HEAD_SHA}}",
        "{{DESTINO_BASE_SHA}}",
        "{{DESTINO_HEAD_SHA}}",
        "{{RUTA_SANDBOX_SALIDA}}",
        "{{RUTA_LEDGER_ROTACION}}",
        "{{NIVEL_AUDITORIA}}",
        "{{CORTE_FECHA_HORA}}",
        "{{PASADA}}",
    }
)

SURFACE_TABLE = "TABLA_SUPERFICIES"
EXPECTED_SURFACE_COUNT = 8
MUTATING_FLAGS = ("--generate", "--apply", "--yes", "--publish-index", "--sync")
TABLE_NAMES = (
    "TABLA_PASADAS",
    "TABLA_DISPARADOR_PRE_S",
    "TABLA_NIVELES",
    "TABLA_CLASES",
)
FORMAT_PREFIXES = (
    "Pipeline:",
    "Nivel:",
    "Pasada:",
    "HEADs auditados:",
    "Preflight de marcadores:",
    "Por superficie",
    "Diffs propuestos:",
    "HANDOFF a",
    "Lentes:",
)


def read_template() -> str:
    """Read the production template with an explicit filesystem boundary.

    Before: the template path identifies the only production document under
    test.
    During: read it as UTF-8 and convert filesystem failures into a useful
    assertion failure.
    After: return the complete Markdown text.
    """
    try:
        return TEMPLATE_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise AssertionError(f"no se pudo leer la plantilla: {TEMPLATE_PATH}") from exc


def marker_list(text: str) -> set[str]:
    """Extract the closed marker declaration from section 0.

    Before: ``text`` is the full template.
    During: bound extraction to the conventions section and collect only
    complete marker tokens.
    After: return the declared marker set.
    """
    start = text.find("La lista cerrada de marcadores")
    end = text.find("Todos los SHA", start)
    assert start >= 0 and end >= 0, "falta la lista cerrada de s.0"
    return set(MARKER_RE.findall(text[start:end]))


def body_markers(text: str) -> set[str]:
    """Extract marker tokens outside the closed declaration in section 0.

    Before: ``text`` has a conventions section and a body.
    During: remove only the declaration section before scanning.
    After: return exactly the markers used by the instantiated brief body.
    """
    declaration = text.find("La lista cerrada de marcadores")
    body_start = text.find("Datos de esta instancia:", declaration)
    assert declaration >= 0 and body_start >= 0, "falta la declaracion de marcadores"
    return set(MARKER_RE.findall(text[:declaration] + text[body_start:]))


def instantiate(text: str, *, light: bool = False) -> str:
    """Instantiate every declared marker with deterministic sample values.

    Before: the template contains the closed marker list.
    During: substitute all markers; in LIGERO use the required ``N/A`` value
    for the second lens.
    After: return a concrete brief candidate for marker checks.
    """
    values = {marker: f"VALUE_{marker[2:-2]}" for marker in marker_list(text)}
    if light and "{{LENTE_2}}" in values:
        values["{{LENTE_2}}"] = "N/A"
    result = text
    for marker, value in values.items():
        result = result.replace(marker, value)
    return result


def parse_table(text: str, name: str) -> tuple[list[str], list[dict[str, str]]]:
    """Parse a named Markdown table immediately after its exact marker.

    Before: the template has ``<!-- TABLA: NAME -->`` and a pipe table.
    During: parse the header and rows until the next non-table line.
    After: return normalized headers and row dictionaries.
    """
    marker = f"<!-- TABLA: {name} -->"
    assert marker in text, f"falta el marcador de tabla {name}"
    tail = text.split(marker, 1)[1].lstrip("\r\n")
    lines = tail.splitlines()
    table_lines = [line.strip() for line in lines if line.strip().startswith("|")]
    assert len(table_lines) >= 2, f"tabla vacia: {name}"
    headers = [cell.strip() for cell in table_lines[0].strip("|").split("|")]
    rows: list[dict[str, str]] = []
    for line in table_lines[2:]:
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != len(headers):
            break
        rows.append(dict(zip(headers, cells, strict=True)))
    return headers, rows


def code_block(text: str, label: str) -> str:
    """Extract one labeled fenced code block without interpreting its JSON.

    Before: ``label`` precedes a fenced block in the template.
    During: isolate the first block after the label.
    After: return its body exactly as it will be handed to a validator.
    """
    start = text.find(label)
    assert start >= 0, f"falta el bloque {label}"
    fence = text.find("```", start)
    assert fence >= 0, f"falta apertura de bloque {label}"
    body_start = text.find("\n", fence) + 1
    body_end = text.find("```", body_start)
    assert body_start > 0 and body_end >= body_start, f"bloque incompleto {label}"
    return text[body_start:body_end].strip()


def surface_rows(text: str) -> list[dict[str, str]]:
    """Return the eight rows of the read-only surface map."""
    _headers, rows = parse_table(text, SURFACE_TABLE)
    return rows


def assert_surface_table(text: str) -> None:
    """Validate scripts, help exits, and cited flags for all surface rows.

    Before: the surface table is a candidate template text.
    During: resolve each cited script, run its real ``--help`` where the
    contract permits it, and check every cited flag against help or source.
    After: all eight rows are complete and executable evidence is present.
    """
    rows = surface_rows(text)
    assert len(rows) == EXPECTED_SURFACE_COUNT
    required = {"superficie", "comando"}
    assert required.issubset(rows[0])
    seen_scripts: set[str] = set()
    for row in rows:
        command = row["comando"]
        help_texts: list[str] = []
        source_texts: list[str] = []
        for relative in SCRIPT_RE.findall(command):
            seen_scripts.add(relative)
            path = REPO_ROOT / relative
            assert path.is_file(), f"script inexistente: {relative}"
            if relative == "scripts/discover_skills.py":
                source_texts.append(path.read_text(encoding="utf-8"))
                continue
            result = subprocess.run(
                [sys.executable, str(path), "--help"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, (
                f"--help fallo para {relative}: {result.stdout}{result.stderr}"
            )
            help_texts.append(result.stdout + result.stderr)
        for flag in FLAG_RE.findall(command):
            if flag == "--check-contract" and source_texts:
                assert any(flag in source for source in source_texts)
            else:
                assert any(flag in help_text for help_text in help_texts), (
                    f"{flag} no aparece en --help de los scripts de la fila"
                )
    assert len(seen_scripts) == 7


def assert_no_mutators(text: str) -> None:
    """Reject mutating flags in commands and require the two hard prohibitions."""
    for row in surface_rows(text):
        command = row["comando"]
        for flag in MUTATING_FLAGS:
            assert flag not in command
        if "--sync" in command:
            assert "--dry-run" in command
    assert "destination_context.py --bootstrap" in text
    assert "agent_controller --validate" in text
    assert "--no-heal" in text
    assert "run_pytest_safe.py" in text
    assert "en ningun nivel" in " ".join(text.lower().split())


def load_wired_detector():
    """Load the detector by filesystem path, as required by m-10."""
    path = REPO_ROOT / "scripts" / "check_prompt_wired_invocations.py"
    spec = importlib.util.spec_from_file_location("wired_detector_for_tr_doc", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_prompt_copy(root: Path, text: str) -> Path:
    """Write a complete prompt-root copy for the detector probe."""
    prompt_dir = root / "prompts"
    prompt_dir.mkdir()
    target = prompt_dir / TEMPLATE_PATH.name
    target.write_text(text, encoding="utf-8", newline="\n")
    return target


def run_lens_validator(path: Path) -> subprocess.CompletedProcess[str]:
    """Run the production adversarial-sidecar validator and preserve its rc."""
    return subprocess.run(
        [sys.executable, str(ADVERSARIAL_VALIDATOR), "--sidecar", str(path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def assert_json_sidecar(data: Any) -> None:
    """Validate the ten-key TR-DOC sidecar example shape."""
    required = {
        "pipeline_id",
        "pasada",
        "nivel",
        "motor_sha",
        "destino_sha",
        "started_at",
        "finished_at",
        "informe",
        "informe_sha256",
        "hallazgos",
    }
    assert isinstance(data, dict)
    assert set(data) == required
    assert data["pasada"] in {"POST-S", "PRE-S"}
    assert data["nivel"] in {"LIGERO", "COMPLETO"}
    assert isinstance(data["motor_sha"], str) and len(data["motor_sha"]) == 40
    assert isinstance(data["destino_sha"], str) and len(data["destino_sha"]) == 40
    assert isinstance(data["informe_sha256"], str)
    assert len(data["informe_sha256"]) == 64
    assert isinstance(data["hallazgos"], list)
    for finding in data["hallazgos"]:
        assert finding["id"].startswith("DOC-")
        assert finding["superficie"] in range(1, 9)
        assert finding["clase"] in {"M", "M-BLOQ", "D", "V"}
        assert "disposicion" in finding


def test_m80_instantiation_leaves_no_unresolved_markers() -> None:
    """m-80: complete and light instances have no opening or closing markers."""
    text = read_template()
    assert marker_list(text) == EXPECTED_MARKERS
    for light in (False, True):
        instance = instantiate(text, light=light)
        assert "{{" not in instance
        assert "}}" not in instance


@pytest.mark.parametrize(
    "mutation",
    (
        lambda text: text + "\n{{MARCADOR_EXTRA}}\n",
        lambda text: text.replace(
            "`{{LENTE_2}}`,",
            "",
            1,
        ),
        lambda text: text + "\n}}\n",
    ),
)
def test_m80_mutations_are_discriminated(mutation) -> None:
    """m-80 controls: extra, undeclared-light, and orphan-close mutations fail."""
    candidate = mutation(read_template())
    instance = instantiate(candidate, light=True)
    with pytest.raises(AssertionError):
        assert "{{" not in instance and "}}" not in instance


def test_m81_marker_sets_match_in_both_directions() -> None:
    """m-81: the body marker set equals the closed declaration."""
    text = read_template()
    assert marker_list(text) == body_markers(text)


def test_m81_declared_unused_marker_mutation_fails() -> None:
    """m-81 control: a declared marker without body use is rejected."""
    text = read_template()
    start = text.find("## 0. Convenciones")
    candidate = text[:start] + text[start:].replace(
        "{{PASADA}}", "{{PASADA}} {{DECLARADO_SIN_USO}}", 1
    )
    assert marker_list(candidate) != body_markers(candidate)


def test_m82_surface_commands_exist_and_have_read_only_help() -> None:
    """m-82: all eight rows and seven scripts are real and help-addressable."""
    assert_surface_table(read_template())


def test_m82_surface_script_and_row_mutations_fail() -> None:
    """m-82 controls: missing script, missing row, and renamed flag fail."""
    text = read_template()
    missing_script = text.replace(
        "scripts/flight/check_pilares_views_fresh.py",
        "scripts/flight/check_pilares_views_fresh_missing.py",
        1,
    )
    with pytest.raises(AssertionError):
        assert_surface_table(missing_script)
    missing_row = text.replace(
        "| 8 Estado de proyecto | lectura manual de `PROJECT.md` y `CHANGELOG.md` |\n",
        "",
        1,
    )
    with pytest.raises(AssertionError):
        assert_surface_table(missing_row)
    bad_flag = text.replace(
        "python scripts/flight/check_pilares_views_fresh.py --check",
        "python scripts/flight/check_pilares_views_fresh.py --chek",
        1,
    )
    with pytest.raises(AssertionError):
        assert_surface_table(bad_flag)
    invented_late_flag = text.replace(
        "en COMPLETO añadir `--audit-publication`",
        "en COMPLETO añadir `--audit-publication-inventada`",
        1,
    )
    with pytest.raises(AssertionError):
        assert_surface_table(invented_late_flag)


def test_m83_surface_commands_are_non_mutating() -> None:
    """m-83: commands have no mutator flags and name both forbidden paths."""
    assert_no_mutators(read_template())


def test_m83_mutant_generate_is_rejected() -> None:
    """m-83 control: replacing a check flag with generate turns the test red."""
    candidate = read_template().replace(
        "python scripts/flight/check_pilares_views_fresh.py --check",
        "python scripts/flight/check_pilares_views_fresh.py --generate",
        1,
    )
    with pytest.raises(AssertionError):
        assert_no_mutators(candidate)


def test_m84_levels_table_has_exact_contract() -> None:
    """m-84: level rows and all eight value cells are fixed."""
    headers, rows = parse_table(read_template(), "TABLA_NIVELES")
    assert headers == ["nivel", "fases", "rotacion", "lentes", "se activa cuando"]
    assert len(rows) == 2
    by_level = {row["nivel"]: row for row in rows}
    assert by_level["LIGERO"] == {
        "nivel": "LIGERO",
        "fases": "1-2",
        "rotacion": "no",
        "lentes": "1",
        "se activa cuando": "por defecto",
    }
    complete = by_level["COMPLETO"]
    assert complete["fases"] == "1-5"
    assert complete["rotacion"] == "si"
    assert complete["lentes"] == "2"
    for trigger in (
        "MANIFEST.*",
        "AGENTS.md",
        "CLAUDE.md",
        "canon de pilares",
        "dos o mas capas",
        "ultimo-pipeline-del-vuelo",
    ):
        assert trigger in complete["se activa cuando"]


@pytest.mark.parametrize(
    "mutation",
    (
        lambda text: text.replace("| LIGERO |", "| LIGERO | 1-2 | no | 2 |", 1),
        lambda text: text.replace(
            "ultimo-pipeline-del-vuelo", "ultimo-pipeline-del-vuelo-mutado", 1
        ),
        lambda text: text.replace("<!-- TABLA: TABLA_NIVELES -->", "", 1),
    ),
)
def test_m84_level_mutations_fail(mutation) -> None:
    """m-84 controls: lens count, trigger literal, and table label are pinned."""
    candidate = mutation(read_template())
    with pytest.raises((AssertionError, KeyError)):
        text = candidate
        headers, rows = parse_table(text, "TABLA_NIVELES")
        assert headers == ["nivel", "fases", "rotacion", "lentes", "se activa cuando"]
        by_level = {row["nivel"]: row for row in rows}
        assert by_level["LIGERO"]["lentes"] == "1"
        assert "`ultimo-pipeline-del-vuelo`" in by_level["COMPLETO"]["se activa cuando"]


def test_m85_passes_and_pre_s_trigger_tables_are_exact() -> None:
    """m-85: both pass tables, the two branches, and the 5.ter route are present."""
    text = read_template()
    _headers, passes = parse_table(text, "TABLA_PASADAS")
    assert len(passes) == 2
    by_pass = {row["pasada"]: row for row in passes}
    assert by_pass["POST-S"]["empieza"] == "tras el fin de S"
    assert by_pass["PRE-S"]["termina"] == "antes de lanzar S"
    assert all("durante S" not in row["empieza"] + row["termina"] for row in passes)
    _headers, branches = parse_table(text, "TABLA_DISPARADOR_PRE_S")
    assert {row["rama"] for row in branches} == {"1", "2"}
    assert "prompts/orchestrator_session_close_full_audit.md" in text
    assert "NINGUNA otra superficie puede estar mutando" not in text


def test_m85_table_mutations_fail() -> None:
    """m-85 controls: during-S wording, missing branch, and copied 5.ter text fail."""
    text = read_template()
    mutations = (
        text.replace("tras el fin de S", "durante S", 1),
        text.replace("| 2 |", "| 3 |", 1),
        text + "\nNINGUNA otra superficie puede estar mutando\n",
    )
    for candidate in mutations:
        with pytest.raises(AssertionError):
            _headers, passes = parse_table(candidate, "TABLA_PASADAS")
            by_pass = {row["pasada"]: row for row in passes}
            assert by_pass["POST-S"]["empieza"] == "tras el fin de S"
            _headers, branches = parse_table(candidate, "TABLA_DISPARADOR_PRE_S")
            assert {row["rama"] for row in branches} == {"1", "2"}
            assert "NINGUNA otra superficie puede estar mutando" not in candidate


def test_m86_pytest_prohibition_is_level_unbounded() -> None:
    """m-86: the TR and Revisor prohibit pytest-safe at every level."""
    assert_no_mutators(read_template())


def test_m86_restricting_to_all_is_rejected() -> None:
    """m-86 control: a prohibition limited to all-level is insufficient."""
    candidate = " ".join(read_template().split()).replace(
        "en ningun nivel", "con --level all", 1
    )
    with pytest.raises(AssertionError):
        assert "en ningun nivel" in candidate.lower()


def test_m87_classes_and_pass_producer_are_consistent() -> None:
    """m-87: all four classes and the PRE-S-only M-BLOQ rule are fixed."""
    _headers, classes = parse_table(read_template(), "TABLA_CLASES")
    assert {row["clase"] for row in classes} == {"M", "M-BLOQ", "D", "V"}
    by_class = {row["clase"]: row for row in classes}
    assert by_class["M"]["cuando se aplica"] == "pipeline siguiente"
    assert by_class["M-BLOQ"]["cuando se aplica"] == "solo desde PRE-S, antes de PS"
    _headers, passes = parse_table(read_template(), "TABLA_PASADAS")
    assert (
        "M-BLOQ"
        not in next(row for row in passes if row["pasada"] == "POST-S")[
            "puede producir"
        ]
    )
    assert (
        "M-BLOQ"
        in next(row for row in passes if row["pasada"] == "PRE-S")["puede producir"]
    )


def test_m87_class_mutations_fail() -> None:
    """m-87 controls: POST-S M-BLOQ and non-next-pipeline M are rejected."""
    text = read_template()
    for candidate in (
        text.replace(
            "| POST-S | tras el fin de S | en paralelo con PP, P y L2; no bloquea push ni CERRADO de N | M, D, V |",
            "| POST-S | tras el fin de S | en paralelo con PP, P y L2; no bloquea push ni CERRADO de N | M, M-BLOQ, D, V |",
            1,
        ),
        text.replace(
            "| M | motor | pipeline siguiente | celda IM del pipeline siguiente |",
            "| M | motor | este pipeline | celda IM del pipeline siguiente |",
            1,
        ),
    ):
        with pytest.raises(AssertionError):
            _headers, passes = parse_table(candidate, "TABLA_PASADAS")
            post = next(row for row in passes if row["pasada"] == "POST-S")
            assert "M-BLOQ" not in post["puede producir"]
            _headers, classes = parse_table(candidate, "TABLA_CLASES")
            by_class = {row["clase"]: row for row in classes}
            assert by_class["M"]["cuando se aplica"] == "pipeline siguiente"


def test_m88_sidecar_examples_match_real_validators(tmp_path: Path) -> None:
    """m-88: TR sidecar JSON has ten keys and complete lenses validate rc 0."""
    text = read_template()
    sidecar = json.loads(code_block(text, "EJEMPLO_SIDECAR_TR_DOC"))
    assert_json_sidecar(sidecar)
    lens_path = tmp_path / "lenses.json"
    lens_path.write_text(code_block(text, "EJEMPLO_LENTES_COMPLETO"), encoding="utf-8")
    result = run_lens_validator(lens_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_m88_sidecar_mutations_fail(tmp_path: Path) -> None:
    """m-88 controls: missing key, one lens, and missing verdict all fail."""
    text = read_template()
    sidecar = json.loads(code_block(text, "EJEMPLO_SIDECAR_TR_DOC"))
    sidecar.pop("finished_at")
    with pytest.raises(AssertionError):
        assert_json_sidecar(sidecar)
    lenses = json.loads(code_block(text, "EJEMPLO_LENTES_COMPLETO"))
    one_lens = tmp_path / "one.json"
    one_lens.write_text(
        json.dumps({**lenses, "lentes": lenses["lentes"][:1]}), encoding="utf-8"
    )
    assert run_lens_validator(one_lens).returncode == 1
    no_verdict = tmp_path / "no-verdict.json"
    broken = json.loads(json.dumps(lenses))
    broken["lentes"][0].pop("verdict")
    no_verdict.write_text(json.dumps(broken), encoding="utf-8")
    assert run_lens_validator(no_verdict).returncode == 1


def test_m89_ready_format_and_retirement_criterion() -> None:
    """m-89: the nine ready prefixes and literal retirement criterion are fixed."""
    text = read_template()
    block = code_block(text, "FORMATO_LISTO")
    lines = [line for line in block.splitlines() if line.strip()]
    assert len(lines) == len(FORMAT_PREFIXES)
    assert all(
        line.startswith(prefix)
        for line, prefix in zip(lines, FORMAT_PREFIXES, strict=True)
    )
    retirement = next(
        line for line in text.splitlines() if line.startswith("CRITERIO_RETIRADA:")
    )
    assert "10" in retirement
    assert "perfil vuelo" in retirement


def test_m89_ready_and_retirement_mutations_fail() -> None:
    """m-89 controls: HANDOFF and the literal ten-pipeline criterion are required."""
    text = read_template()
    no_handoff = text.replace(
        "HANDOFF a {{COORDINADORA}}", "HANDOFF {{COORDINADORA}}", 1
    )
    with pytest.raises(AssertionError):
        block = code_block(no_handoff, "FORMATO_LISTO")
        assert all(
            line.startswith(prefix)
            for line, prefix in zip(block.splitlines(), FORMAT_PREFIXES, strict=True)
        )
    retirement = next(
        line for line in text.splitlines() if line.startswith("CRITERIO_RETIRADA:")
    )
    no_ten = retirement.replace("10", "11", 1)
    with pytest.raises(AssertionError):
        assert "10" in no_ten and "perfil vuelo" in no_ten


def test_m09_template_suite_constraint_is_preserved() -> None:
    """m-09: the new template cites only the view form of the pillar canon."""
    text = read_template()
    assert ".agent/rules/common/vuelo_pilares.md" not in text
    assert "canon de pilares (`vuelo_pilares.md`)" in text


def test_m10_wired_detector_classifies_a_copy_without_findings(tmp_path: Path) -> None:
    """m-10: route-loaded classify sees citations and reports no new finding."""
    detector = load_wired_detector()
    write_prompt_copy(tmp_path, read_template())
    citations = detector.collect_citations(tmp_path)
    findings, infos = detector.classify(citations, detector._load_guard_wiring())
    assert not findings
    assert infos


def test_m10_unwired_script_mutation_is_detected(tmp_path: Path) -> None:
    """m-10 control: an unclassified guard citation produces one finding."""
    detector = load_wired_detector()
    candidate = read_template() + "\n`python scripts/check_inexistente_tr_doc.py`\n"
    write_prompt_copy(tmp_path, candidate)
    citations = detector.collect_citations(tmp_path)
    findings, _infos = detector.classify(citations, detector._load_guard_wiring())
    assert any(item[0] == "check_inexistente_tr_doc" for item in findings)


def test_d80_is_explicitly_deferred_to_first_real_run() -> None:
    """d-80: first-run measurement remains deferred with its condition."""
    text = read_template()
    assert "d-80" in text
    assert "DIFERIDO" in text
    assert "primera corrida real" in text
