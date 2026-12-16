"""WOT-2026-074c/WOT-2026-275: la superficie .claude no cita rutas muertas, cleanup_legacy no contradice guias y agent_controller.py siempre lleva --project-root.

Tres contratos:
1. Los slash commands/agents/README de .claude no citan reglas legacy inexistentes
   ni rutas `.agent/**/*.md` que no existan en el arbol.
2. Ningun nombre de LegacyCleanup.OLD_SCRIPT_NAMES / OLD_CONFIG_FILES es un fichero
   que UPGRADE_CLEANUP_GUIDE.md ordena conservar (``Keep `X```).
3. Toda invocacion a `agent_controller.py` en `.claude/commands/*.md` y
   `.claude/agents/*.md` lleva `--project-root <valor-real>` (nunca vacio ni
   `.`) o un aviso explicito `code-only` (WOT-2026-275).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from scripts.cleanup_legacy import LegacyCleanup


REPO_ROOT = Path(__file__).resolve().parents[2]

CLAUDE_SURFACES = [
    ".claude/commands/agent-build.md",
    ".claude/commands/agent-plan.md",
    ".claude/commands/agent-review.md",
    ".claude/agents/builder.md",
    ".claude/agents/manager.md",
]

# Reglas legacy que nunca existieron en el motor ni en el destino.
LEGACY_RULE_NAMES = re.compile(
    r"\.agent_common_rules\.md|\.builder_rules|\.manager_rules|collaboration/constitution\.md"
)
# Rutas .md citadas en backticks bajo .agent/.
AGENT_MD_CITATION = re.compile(r"`(\.agent/[^`\s]+\.md)`")
KEEP_DIRECTIVE = re.compile(r"Keep `([^`]+)`")

# WOT-2026-275: ambito dinamico (matriz P29 fila a) -- cualquier .md nuevo en
# estos dos directorios que invoque agent_controller.py cae bajo el mismo
# contrato, no solo los 8 nombrados en la ficha.
AGENT_CONTROLLER_SURFACES = sorted(
    str(p.relative_to(REPO_ROOT)).replace("\\", "/")
    for pattern in (".claude/commands/*.md", ".claude/agents/*.md")
    for p in REPO_ROOT.glob(pattern)
)

# Solo cuenta como invocacion si "python" precede a la ruta del script en la
# misma linea; una mencion suelta del fichero (p. ej. en una lista de
# "Archivos Criticos") no es una invocacion y no debe disparar el detector.
AGENT_CONTROLLER_INVOCATION = re.compile(r"python\s+\S*agent_controller\.py")

# DoD (a) admite dos salidas: --project-root <marcador-no-literal> o un aviso
# explicito code-only (cwd=motor). "." y un flag sin valor cuentan como
# default silencioso (incidente WOT-2026-022c: en cwd=motor "." resuelve el
# motor igual que el fallback que el ticket quiere eliminar).
PROJECT_ROOT_VALUE = re.compile(r"--project-root(?:\s+(\S+))?")
CODE_ONLY_AVISO = re.compile(r"code-only", re.IGNORECASE)


def _project_root_value(line: str) -> str | None:
    """Valor literal pasado a --project-root en ``line``, o None si falta.

    Before: ``line`` es una linea de texto que puede contener ``--project-root``.
    During: toma el primer token tras el flag y recorta comillas/backticks/
        puntuacion de los extremos (los .md citan el comando entre backticks).
    After: devuelve el valor recortado (cadena vacia si el flag no llevaba
        valor real) o None si el flag no aparece en la linea.
    """
    match = PROJECT_ROOT_VALUE.search(line)
    if match is None:
        return None
    raw = match.group(1) or ""
    return raw.strip("`.,()\"'")


def find_agent_controller_invocations_without_project_root(text: str) -> list[str]:
    """Lineas que invocan agent_controller.py sin --project-root real ni aviso.

    Before: ``text`` es el contenido completo de un fichero de superficie .claude.
    During: por cada linea que invoca ``agent_controller.py`` (precedida de
        ``python``), salta las que llevan un
        aviso ``code-only`` explicito; de las demas, exige un valor de
        ``--project-root`` distinto de vacio, de ``.`` y que no sea otro flag
        (DoD a).
    After: lista (puede ser vacia) de las lineas ofensoras; solo lectura.
    """
    offenders: list[str] = []
    for line in text.splitlines():
        if not AGENT_CONTROLLER_INVOCATION.search(line):
            continue
        if CODE_ONLY_AVISO.search(line):
            continue
        value = _project_root_value(line)
        if value is None or value in {"", "."} or value.startswith("-"):
            offenders.append(line.strip())
    return offenders


def find_dead_refs(root: Path, surface: Path) -> list[str]:
    """Devuelve las referencias muertas citadas por un fichero de superficie.

    Before: ``surface`` es un fichero de texto UTF-8 legible; ``root`` es la raiz
        contra la que se resuelven las rutas ``.agent/...`` citadas.
    During: lee el texto, busca nombres legacy conocidos y rutas ``.agent/**.md``
        en backticks; comprueba la existencia de estas ultimas bajo ``root``.
        Solo lectura de disco, sin efectos colaterales.
    After: lista (posiblemente vacia) de referencias muertas, sin duplicados.
        Lanza ``OSError``/``UnicodeDecodeError`` si el fichero no se puede leer.
    """
    text = surface.read_text(encoding="utf-8")
    dead: list[str] = [m.group(0) for m in LEGACY_RULE_NAMES.finditer(text)]
    dead.extend(
        cited
        for cited in AGENT_MD_CITATION.findall(text)
        if not (root / cited).exists()
    )
    return sorted(set(dead))


def find_kept_files_listed_for_removal(
    guide_text: str, removal_names: list[str]
) -> list[str]:
    """Devuelve los nombres de ``removal_names`` que la guia manda conservar.

    Before: ``guide_text`` es el texto de UPGRADE_CLEANUP_GUIDE.md (o equivalente).
    During: extrae cada ``Keep `X``` y compara por basename con ``removal_names``.
    After: lista ordenada de contradicciones; vacia si no hay ninguna.
    """
    kept = {Path(m).name for m in KEEP_DIRECTIVE.findall(guide_text)}
    return sorted({Path(n).name for n in removal_names} & kept)


@pytest.mark.parametrize("rel", CLAUDE_SURFACES)
def test_real_claude_surface_has_no_dead_refs(rel: str) -> None:
    """Before: arbol real del motor. After: la superficie no cita rutas muertas."""
    surface = REPO_ROOT / rel
    assert surface.is_file(), f"superficie ausente: {rel}"
    assert find_dead_refs(REPO_ROOT, surface) == []


def test_readme_does_not_claim_legacy_archive() -> None:
    """El README no puede afirmar que las reglas viven en .agent/legacy/ (no existe)."""
    assert not (REPO_ROOT / ".agent" / "legacy").exists()
    readme = (REPO_ROOT / ".claude" / "README.md").read_text(encoding="utf-8")
    assert ".agent/legacy" not in readme
    assert LEGACY_RULE_NAMES.search(readme) is None


def test_dead_ref_detector_bites_on_legacy_names_and_missing_paths(
    tmp_path: Path,
) -> None:
    """Caso negativo: el detector muerde ante nombres legacy y rutas inexistentes."""
    (tmp_path / ".agent" / "rules").mkdir(parents=True)
    (tmp_path / ".agent" / "rules" / "real.md").write_text("ok", encoding="utf-8")
    bad = tmp_path / "bad.md"
    bad.write_text(
        "Lee `.agent_common_rules.md`, `.builder_rules`, `.manager_rules` y "
        "`.agent/collaboration/constitution.md`, `.agent/rules/missing.md`.",
        encoding="utf-8",
    )
    good = tmp_path / "good.md"
    good.write_text("Lee `.agent/rules/real.md` y `AGENTS.md`.", encoding="utf-8")

    dead = find_dead_refs(tmp_path, bad)
    assert ".agent_common_rules.md" in dead
    assert ".builder_rules" in dead
    assert ".manager_rules" in dead
    assert "collaboration/constitution.md" in dead
    assert ".agent/rules/missing.md" in dead
    assert find_dead_refs(tmp_path, good) == []


def test_cleanup_lists_do_not_contradict_keep_directives() -> None:
    """Before: guia real. After: ningun fichero a borrar/archivar esta en un ``Keep``."""
    guide = (REPO_ROOT / "UPGRADE_CLEANUP_GUIDE.md").read_text(encoding="utf-8")
    assert "UPGRADE_GUIDE.md" in KEEP_DIRECTIVE.findall(guide), (
        "guia sin su Keep esperado"
    )
    removal = list(LegacyCleanup.OLD_SCRIPT_NAMES) + list(
        LegacyCleanup.OLD_CONFIG_FILES
    )
    assert find_kept_files_listed_for_removal(guide, removal) == []
    assert "UPGRADE_GUIDE.md" not in LegacyCleanup.OLD_CONFIG_FILES
    assert "detect_agent_system_version.py" not in LegacyCleanup.OLD_SCRIPT_NAMES


def test_keep_contradiction_detector_bites() -> None:
    """Caso negativo: una lista que incluye un fichero ``Keep`` se detecta."""
    guide = "- Keep `UPGRADE_GUIDE.md` at the root.\n- Keep `scripts/foo.py` too."
    found = find_kept_files_listed_for_removal(
        guide, ["UPGRADE_GUIDE.md", "scripts/foo.py", "other.txt"]
    )
    assert found == ["UPGRADE_GUIDE.md", "foo.py"]
    assert find_kept_files_listed_for_removal(guide, ["other.txt"]) == []


@pytest.mark.parametrize("rel", AGENT_CONTROLLER_SURFACES)
def test_claude_surface_agent_controller_invocation_has_project_root(rel: str) -> None:
    """Before: arbol real del motor. After: cada invocacion declara --project-root real o aviso code-only (DoD a)."""
    surface = REPO_ROOT / rel
    assert surface.is_file(), f"superficie ausente: {rel}"
    text = surface.read_text(encoding="utf-8")
    offenders = find_agent_controller_invocations_without_project_root(text)
    assert offenders == [], (
        f"{rel}: invocacion a agent_controller.py sin --project-root real ni "
        f"aviso code-only: {offenders}"
    )


def test_agent_controller_detector_bites_on_missing_dot_and_empty_project_root() -> (
    None
):
    """Caso negativo (DoD b): bare, '.', flag sin valor caen; marcador y aviso code-only pasan."""
    bare = "1. Ejecuta `python .agent/agent_controller.py`.\n"
    dot = "1. Ejecuta `python .agent/agent_controller.py --project-root .`.\n"
    flag_then_another_flag = (
        "1. Ejecuta `python .agent/agent_controller.py --project-root --json`.\n"
    )
    trailing_flag_only = (
        "1. Ejecuta `python .agent/agent_controller.py --project-root`.\n"
    )
    marker = (
        "1. Ejecuta `python .agent/agent_controller.py --project-root "
        "<workspace>` (sustituye `<workspace>` por el workspace activo).\n"
    )
    aviso = (
        "1. Ejecuta `python .agent/agent_controller.py` (solo valido en "
        "code-only mode, cwd=motor).\n"
    )
    for offender_text in (bare, dot, flag_then_another_flag, trailing_flag_only):
        assert (
            find_agent_controller_invocations_without_project_root(offender_text) != []
        )
    assert find_agent_controller_invocations_without_project_root(marker) == []
    assert find_agent_controller_invocations_without_project_root(aviso) == []


def test_agent_build_mutant_without_project_root_is_caught() -> None:
    """Mutante DoD (c): quitar o degradar --project-root en agent-build.md real enciende el detector."""
    real = (REPO_ROOT / ".claude" / "commands" / "agent-build.md").read_text(
        encoding="utf-8"
    )
    assert find_agent_controller_invocations_without_project_root(real) == []
    mutated_removed = real.replace(" --project-root <workspace>", "")
    assert find_agent_controller_invocations_without_project_root(mutated_removed) != []
    mutated_dot = real.replace("--project-root <workspace>", "--project-root .")
    assert find_agent_controller_invocations_without_project_root(mutated_dot) != []
