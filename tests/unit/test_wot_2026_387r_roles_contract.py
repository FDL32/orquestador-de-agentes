"""Contract tests for the WOT-2026-387r ancestor roster reference."""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest
from scripts.flight import flight_roles


ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = (
    ROOT / "prompts" / "vuelo_pilares_templates" / "MANIFIESTO_ARRANQUE_ROLES.md"
)
CONSUMER_PATHS = (
    ROOT / "scripts" / "flight" / "flight_stall_check.py",
    ROOT / "scripts" / "flight" / "post_relevo_check.py",
)
ROSTER_KEY = "ancestro_directo"
SECTION_HEADER = "## I) Clave de roster"
ALIAS_RE = re.compile(r"(?<![\w])(?:ancestro|ancestor_directo)(?![\w])")


def _section_i(text: str) -> str:
    """Return the real I section or fail when the new contract is absent.

    Before: ``text`` is a candidate role manifest.
    During: isolate section I up to the next top-level section.
    After: return only the section governed by this ticket.
    """
    match = re.search(r"^## I\).*?(?=^## |\Z)", text, flags=re.MULTILINE | re.DOTALL)
    assert match is not None, "manifest is missing section I"
    return match.group(0)


def _has_ancestor_reader(source: str) -> bool:
    """Find the canonical active-role lookup through the parsed Python source.

    Before: ``source`` is source read from ``flight_roles.py`` or its temporary
        mutation copy.
    During: inspect calls to ``active_roles.get`` in the Python AST.
    After: return whether the exact canonical roster key is read.
    """
    tree = ast.parse(source)
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "active_roles"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == ROSTER_KEY
        for node in ast.walk(tree)
    )


def _assert_r1_manifest_key(manifest: str) -> None:
    """Assert one canonical heading and no alias in the real I section.

    Before: ``manifest`` is the checked-in role manifest.
    During: count the canonical heading and reject the two ticket-defined aliases.
    After: exactly one canonical roster key is declared.
    """
    section = _section_i(manifest)
    headings = re.findall(
        rf"^{re.escape(SECTION_HEADER)} `([^`]+)`$", manifest, flags=re.MULTILINE
    )
    assert headings == [ROSTER_KEY]
    assert section.count(f"`{ROSTER_KEY}`") == 1
    assert ALIAS_RE.search(section) is None


def _assert_r2_canonical_reader(manifest: str, source: str) -> None:
    """Assert delegation and the absence of a second reader in section I.

    Before: ``manifest`` is the real manifest and ``source`` is a reader copy.
    During: inspect the production AST and the manifest's delegation shape.
    After: the manifest remits to one reader without reimplementing its logic.
    """
    section = _section_i(manifest)
    assert _has_ancestor_reader(source), "no canonical roster reader found"
    assert section.count("Lector canonico:") == 1
    assert "scripts/flight/flight_roles.py" in section
    assert section.count("active_roles") == 1
    assert "active_roles.get(" not in section
    assert "active_roles[" not in section
    assert "roster.get(" not in section
    assert "```" not in section
    assert "|" not in section
    for consumer_path in CONSUMER_PATHS:
        consumer = consumer_path.read_text(encoding="utf-8")
        assert f'"{ROSTER_KEY}"' in consumer


def _assert_r3_no_legacy_artifact(manifest: str, artifact_path: Path) -> None:
    """Assert the real artifact is absent and not cited by section I.

    Before: ``manifest`` and ``artifact_path`` describe the checked-in tree or
        a temporary mutant fixture.
    During: inspect the filesystem and the manifest text independently.
    After: no legacy ancestor function artifact or source citation is accepted.
    """
    section = _section_i(manifest)
    assert not artifact_path.exists()
    denial = "No aparece `FUNCION_ancestro.md` como artefacto implementado."
    assert section.count(denial) == 1
    assert manifest.count("FUNCION_ancestro.md") == 1


def test_r1_roster_key_is_canonical_and_shared_with_reader() -> None:
    """R1: the manifest declares the exact key consumed by the real reader.

    Before: the real manifest and production module are loaded from this tree.
    During: check the manifest key and the AST-backed reader key.
    After: one canonical ``ancestro_directo`` declaration is accepted.
    """
    manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    source = inspect.getsource(flight_roles)
    _assert_r1_manifest_key(manifest)
    assert _has_ancestor_reader(source)


def test_r2_reader_is_canonical_and_consumers_are_declared() -> None:
    """R2: the reader remains canonical and both scripts remain consumers.

    Before: production source and consumer files are read from their real paths.
    During: validate the AST reader and the manifest delegation-only section.
    After: the contract cites ``scripts/flight/flight_roles.py`` as the single
        reader. Contract citation: "`scripts/flight/flight_roles.py` es el lector
        canonico del contrato; `flight_stall_check.py` y `post_relevo_check.py`
        son consumidores de la clave, no fuentes adicionales."
    """
    manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    source = inspect.getsource(flight_roles)
    _assert_r2_canonical_reader(manifest, source)


def test_r3_legacy_ancestor_function_is_absent() -> None:
    """R3: no legacy function artifact is present or cited by the manifest.

    Before: the real manifest and real template directory are inspected.
    During: measure both ``Path.exists`` and the section's literal citation.
    After: the unimplemented ``FUNCION_ancestro.md`` remains absent.
    """
    manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    artifact = MANIFEST_PATH.parent / "FUNCION_ancestro.md"
    _assert_r3_no_legacy_artifact(manifest, artifact)


def test_m01_previous_state_and_reachable_mutants_are_rejected(tmp_path: Path) -> None:
    """m-01: every row has a red prior-state fixture and a reachable mutant.

    Before: derive all fixtures from real checked-in artifacts without changing them.
    During: remove the new section, remove the AST lookup, add aliases, duplicate
        reader syntax, and create or cite the forbidden legacy artifact.
    After: each row's assertion rejects both its prior-state gap and its mutant.
    """
    manifest = MANIFEST_PATH.read_text(encoding="utf-8")
    source = inspect.getsource(flight_roles)
    prior_state = re.sub(
        r"\n## I\).*?(?=\n## |\Z)", "", manifest, count=1, flags=re.DOTALL
    )

    with pytest.raises(AssertionError):
        _assert_r1_manifest_key(prior_state)
    alias_manifest = manifest.replace(
        "## I) Clave de roster `ancestro_directo`",
        "## I) Clave de roster `ancestro`",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_r1_manifest_key(alias_manifest)

    with pytest.raises(AssertionError):
        _assert_r2_canonical_reader(prior_state, source)
    no_reader = source.replace(
        'active_roles.get("ancestro_directo")',
        'active_roles.get("ancestor_directo")',
        1,
    )
    with pytest.raises(AssertionError):
        _assert_r2_canonical_reader(manifest, no_reader)
    duplicate_reader = manifest.replace(
        "Lector canonico:",
        '```python\nactive_roles.get("ancestro_directo")\n```\nLector canonico:',
        1,
    )
    with pytest.raises(AssertionError):
        _assert_r2_canonical_reader(duplicate_reader, source)

    legacy = tmp_path / "FUNCION_ancestro.md"
    with pytest.raises(AssertionError):
        _assert_r3_no_legacy_artifact(prior_state, legacy)
    legacy.write_text("legacy", encoding="utf-8")
    with pytest.raises(AssertionError):
        _assert_r3_no_legacy_artifact(manifest, legacy)
    cited_manifest = manifest + "\nFuente: `FUNCION_ancestro.md`\n"
    with pytest.raises(AssertionError):
        _assert_r3_no_legacy_artifact(cited_manifest, tmp_path / "missing.md")
