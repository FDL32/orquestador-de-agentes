"""Contract tests for role-scoped flight-pillar views.

Before: a canonical pillar index and its long-form source files are available
under a temporary directory.
During: generate the CO, IM and TR projections, their indices and the
freshness manifest, then exercise the fail-closed checks and rollback path.
After: generated artifacts preserve the canonical digest and scope rules;
hand edits, broken references, ambiguous aliases and hash divergence fail.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import scripts.flight.check_pilares_views_fresh as views_fresh
import yaml
from scripts.flight.check_pilares_views_fresh import (
    _cells,
    _load_rows,
    activity_anchor_index,
    generate_views_and_indices,
    resolve_alias,
    run_pilares_views_fresh_check,
    verify_views_fresh,
)


MESSAGE_CO = "11111111-1111-4111-8111-111111111111"
MESSAGE_IM = "22222222-2222-4222-8222-222222222222"
MESSAGE_TR = "33333333-3333-4333-8333-333333333333"

VIEW_FILES = {"CO": "vista_CO.md", "IM": "vista_IM.md", "TR": "vista_TR.md"}
MESSAGE_INDEX_FILE = "indice_messageid.md"
SOURCE_INDEX_FILE = "indice_fuente_larga.md"
ALIAS_INDEX_FILE = "alias_ids.md"
ROOT = Path(__file__).resolve().parents[2]


def _activity_line(
    identifier: str = "A-01",
    name: str = "derivar el latido",
    state: str = "TIPIFICADA",
    owner: str = "aqui",
    program: str = "ninguno",
    control: str = "ninguno",
    debt: str = "ninguna",
) -> str:
    """Build an activity marker without embedding its prefix in this source."""
    return (
        "<"
        + "!-- ACTIVIDAD: "
        + (
            f"{identifier} | {name} | {state} | dueno={owner} | "
            f"programa={program} | control={control} | deuda={debt} -->"
        )
    )


def _write_activity_tree(root: Path, *lines: str) -> Path:
    """Create a minimal activity universe for anchor contract tests."""
    docs = root / ".agent" / "rules" / "common"
    docs.mkdir(parents=True)
    target = docs / "activity.md"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return target


def test_activity_anchor_index_resolves_local_owner_and_contract_shape(
    tmp_path: Path,
) -> None:
    """m-06: local anchors expose the declared interface and resolved owner."""
    target = _write_activity_tree(
        tmp_path, _activity_line(), "procedimiento real tras el ancla"
    )

    result = activity_anchor_index(tmp_path)

    assert result == {
        "A-01": {
            "nombre": "derivar el latido",
            "estado": "TIPIFICADA",
            "dueno": ".agent/rules/common/activity.md:2",
            "cita": ".agent/rules/common/activity.md#ACTIVIDAD: A-01",
            "programa": "ninguno",
            "control": "ninguno",
            "deuda": "ninguna",
            "fuente": ".agent/rules/common/activity.md:1",
        }
    }
    assert target.exists()


def test_activity_anchor_index_rejects_duplicate_ids_with_rule_and_location(
    tmp_path: Path,
) -> None:
    """m-02: duplicate identifiers fail with R1 and route:line."""
    _write_activity_tree(tmp_path, _activity_line(), _activity_line())

    with pytest.raises(ValueError, match=r"R1.*activity\.md:2"):
        activity_anchor_index(tmp_path)


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        (_activity_line(state="BROKEN"), "R2"),
        (_activity_line(debt="WOT-2026-231n"), "R4"),
        (_activity_line(state="PARCIAL", debt="ninguna"), "R4"),
        (_activity_line(state="PARCIAL", owner="ninguno", debt="pendiente"), "R5"),
        (_activity_line(owner="missing.md:1"), "R3"),
        (_activity_line(owner="missing.md#x"), "R3"),
        (_activity_line(identifier="A-1"), "R1"),
        ("<" + "!-- ACTIVIDAD: malformed -->", "GRAMATICA"),
    ],
)
def test_activity_anchor_index_reports_each_shape_rule(
    tmp_path: Path, line: str, rule: str
) -> None:
    """m-02: each malformed shape reports its rule and route:line."""
    _write_activity_tree(tmp_path, line)

    with pytest.raises(ValueError, match=rf"{rule}.*activity\.md:1"):
        activity_anchor_index(tmp_path)


def test_activity_anchor_index_accepts_remote_owner_and_rejects_r6(
    tmp_path: Path,
) -> None:
    """m-02/R3/R6: remote owners resolve and outside anchors fail closed."""
    target = _write_activity_tree(
        tmp_path, _activity_line(owner=".agent/rules/common/remote.md#procedure")
    )
    (target.parent / "remote.md").write_text(
        "header\nprocedure\n", encoding="utf-8", newline="\n"
    )
    assert (
        activity_anchor_index(tmp_path)["A-01"]["dueno"]
        == ".agent/rules/common/remote.md:2"
    )

    outside = tmp_path / "outside.md"
    outside.write_text(
        _activity_line(identifier="A-02", state="NO_TIPIFICADA", debt="pendiente")
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(ValueError, match=r"R6.*outside\.md:1"):
        activity_anchor_index(tmp_path)


def test_activity_anchor_index_rejects_no_tipificada_remote_owner(
    tmp_path: Path,
) -> None:
    """m-02/R5: NO_TIPIFICADA activities cannot have a remote owner."""
    target = _write_activity_tree(
        tmp_path,
        _activity_line(
            state="NO_TIPIFICADA",
            owner=".agent/rules/common/remote.md#procedure",
            debt="pendiente",
        ),
    )
    (target.parent / "remote.md").write_text(
        "header\nprocedure\n", encoding="utf-8", newline="\n"
    )

    with pytest.raises(ValueError, match=r"R5.*activity\.md:1"):
        activity_anchor_index(tmp_path)


def test_activity_anchor_index_rejects_local_owner_on_last_line(
    tmp_path: Path,
) -> None:
    """m-02/R3: local owners require a line after the activity anchor."""
    _write_activity_tree(tmp_path, _activity_line())

    with pytest.raises(ValueError, match=r"R3.*activity\.md:1"):
        activity_anchor_index(tmp_path)


def test_activity_map_is_generated_and_part_of_freshness_contract(
    tmp_path: Path,
) -> None:
    """m-01/m-03/m-05: one seven-cell row is generated and checked fresh."""
    canon, output, _ = _generate(tmp_path)
    _write_activity_tree(tmp_path, _activity_line(), "procedimiento real tras el ancla")

    result = generate_views_and_indices(canon_path=canon, output_dir=output)
    map_path = output / "ACTIVITY_MAP.md"
    content = map_path.read_text(encoding="utf-8")

    assert "la etiqueta la declara el ancla; la semantica no se comprueba" in content
    assert (
        "| A-01 | derivar el latido | .agent/rules/common/activity.md#ACTIVIDAD: A-01 | TIPIFICADA | ninguno | ninguno | ninguna |"
        in content
    )
    row = next(line for line in content.splitlines() if line.startswith("| A-"))
    assert len(row.split("|")[1:-1]) == 7
    assert result["files"]["ACTIVITY_MAP.md"]
    assert verify_views_fresh(canon_path=canon, output_dir=output) is True

    map_path.write_text(
        content.replace("derivar el latido", "latido editado"),
        encoding="utf-8",
        newline="\n",
    )
    assert verify_views_fresh(canon_path=canon, output_dir=output) is False


def test_231y_y01_absent_owner_text_reports_zero(tmp_path: Path) -> None:
    """y01-ausente: a remote owner text must begin a source line."""
    target = _write_activity_tree(
        tmp_path, _activity_line(owner=".agent/rules/common/remote.md#nada")
    )
    (target.parent / "remote.md").write_text(
        "algo nada\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(ValueError, match=r"R3.*activity\.md:1.*A-01.*0"):
        activity_anchor_index(tmp_path)


def test_231y_y01_double_owner_text_reports_two(tmp_path: Path) -> None:
    """y01-doble: two matching source lines are ambiguous."""
    target = _write_activity_tree(
        tmp_path, _activity_line(owner=".agent/rules/common/remote.md#procedure")
    )
    (target.parent / "remote.md").write_text(
        "procedure uno\n   procedure dos\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(ValueError, match=r"R3.*activity\.md:1.*A-01.*2"):
        activity_anchor_index(tmp_path)


@pytest.mark.parametrize(
    "owner",
    (".agent/rules/common/remote.md#", ".agent/rules/common/remote.md#procedure --> x"),
)
def test_231y_y01_invalid_owner_text_is_r3(tmp_path: Path, owner: str) -> None:
    """y01-vacio/y01-cierre: empty or closing owner text is invalid."""
    target = _write_activity_tree(tmp_path, _activity_line(owner=owner))
    (target.parent / "remote.md").write_text(
        "procedure --> x\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(ValueError, match=r"R3.*activity\.md:1.*A-01"):
        activity_anchor_index(tmp_path)


@pytest.mark.parametrize("followup", ("", "   "))
def test_231y_y01_local_owner_requires_non_empty_followup(
    tmp_path: Path, followup: str
) -> None:
    """y01-aqui-vacia/y01-aqui-espacios: local owner content is required."""
    _write_activity_tree(tmp_path, _activity_line(), followup, "texto posterior")
    with pytest.raises(ValueError, match=r"R3.*activity\.md:1.*A-01"):
        activity_anchor_index(tmp_path)


def test_231y_y01_hash_split_resolves_last_heading(tmp_path: Path) -> None:
    """y01-almohadillas: split the owner at the first hash."""
    target = _write_activity_tree(
        tmp_path, _activity_line(owner=".agent/rules/common/remote.md### Titulo dos")
    )
    (target.parent / "remote.md").write_text(
        "# Titulo dos\n## Titulo dos\n", encoding="utf-8", newline="\n"
    )
    assert (
        activity_anchor_index(tmp_path)["A-01"]["dueno"]
        == ".agent/rules/common/remote.md:2"
    )


def test_231y_y02_owner_line_moves_with_inserted_lines(tmp_path: Path) -> None:
    """y02: textual ownership remains attached after preceding insertions."""
    target = _write_activity_tree(
        tmp_path, _activity_line(owner=".agent/rules/common/remote.md#procedure")
    )
    remote = target.parent / "remote.md"
    remote.write_text("header\nprocedure\n", encoding="utf-8", newline="\n")
    assert (
        activity_anchor_index(tmp_path)["A-01"]["dueno"]
        == ".agent/rules/common/remote.md:2"
    )
    remote.write_text("\n" * 10 + "header\nprocedure\n", encoding="utf-8", newline="\n")
    assert (
        activity_anchor_index(tmp_path)["A-01"]["dueno"]
        == ".agent/rules/common/remote.md:12"
    )
    assert remote.read_text(encoding="utf-8").splitlines()[11] == "procedure"


@pytest.mark.parametrize(
    "owner", (".agent/rules/common/remote.md:2", ".agent/rules/common/remote.md")
)
def test_231y_y03_old_owner_shape_is_r3(tmp_path: Path, owner: str) -> None:
    """y03: old and incomplete remote owner shapes are rejected."""
    target = _write_activity_tree(tmp_path, _activity_line(owner=owner), "followup")
    (target.parent / "remote.md").write_text(
        "header\nprocedure\n", encoding="utf-8", newline="\n"
    )
    with pytest.raises(ValueError, match=r"R3.*activity\.md:1.*A-01"):
        activity_anchor_index(tmp_path)


def test_231y_y04_program_subcommand_is_whole_word(tmp_path: Path) -> None:
    """y04-subcomando: a near-match is not a valid subcommand."""
    _write_activity_tree(
        tmp_path, _activity_line(program="scripts/tool.py alta"), "followup"
    )
    tool = tmp_path / "scripts" / "tool.py"
    tool.parent.mkdir()
    for bad in ("altavoz\n", "alta-rapida\n", "--no-alta\n"):
        tool.write_text(bad, encoding="utf-8", newline="\n")
        with pytest.raises(ValueError, match=r"R7.*activity\.md:1.*A-01"):
            activity_anchor_index(tmp_path)
    tool.write_text("alta\n", encoding="utf-8", newline="\n")
    assert activity_anchor_index(tmp_path)["A-01"]["programa"] == "scripts/tool.py alta"


def test_231y_y04_second_program_names_missing_path(tmp_path: Path) -> None:
    """y04-segundo: validation reports the second missing program."""
    _write_activity_tree(
        tmp_path, _activity_line(program="scripts/one.py,scripts/two.py"), "followup"
    )
    tool = tmp_path / "scripts" / "one.py"
    tool.parent.mkdir()
    tool.write_text("one\n", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match=r"R7.*activity\.md:1.*scripts/two\.py"):
        activity_anchor_index(tmp_path)


def test_231y_y05_control_requires_literal_key(tmp_path: Path) -> None:
    """y05-clave: controls require a literal key in their target file."""
    _write_activity_tree(
        tmp_path, _activity_line(control="scripts/check.py#KEY"), "followup"
    )
    control = tmp_path / "scripts" / "check.py"
    control.parent.mkdir()
    control.write_text("OTHER\n", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match=r"R8.*activity\.md:1.*A-01"):
        activity_anchor_index(tmp_path)
    control.write_text("KEY\n", encoding="utf-8", newline="\n")
    assert activity_anchor_index(tmp_path)["A-01"]["control"] == "scripts/check.py#KEY"


@pytest.mark.parametrize("control", ("scripts/check.py", "scripts/check.py#"))
def test_231y_y05_control_shape_is_r8(tmp_path: Path, control: str) -> None:
    """y05-dos-formas: controls need one route and a non-empty key."""
    _write_activity_tree(tmp_path, _activity_line(control=control), "followup")
    control_path = tmp_path / "scripts" / "check.py"
    control_path.parent.mkdir()
    control_path.write_text("KEY\n", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match=r"R8.*activity\.md:1.*A-01"):
        activity_anchor_index(tmp_path)


def test_231y_y05_control_missing_route_is_r8(tmp_path: Path) -> None:
    """y05-ruta: controls cannot point to an absent file."""
    _write_activity_tree(tmp_path, _activity_line(control="scripts/missing.py#KEY"))
    with pytest.raises(ValueError, match=r"R8.*activity\.md:1.*A-01"):
        activity_anchor_index(tmp_path)


def test_231y_y04_untracked_program_becomes_valid_after_git_add(tmp_path: Path) -> None:
    """y04-sin-versionar: program files must be tracked by a Git universe."""
    _write_activity_tree(
        tmp_path, _activity_line(program="scripts/tool.py"), "followup"
    )
    tool = tmp_path / "scripts" / "tool.py"
    tool.parent.mkdir()
    tool.write_text("tool\n", encoding="utf-8", newline="\n")
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True)
    subprocess.run(
        ["git", "add", ".agent/rules/common/activity.md"],
        cwd=tmp_path,
        env=env,
        check=True,
    )
    with pytest.raises(ValueError, match=r"R7.*activity\.md:1.*A-01"):
        activity_anchor_index(tmp_path)
    subprocess.run(["git", "add", "scripts/tool.py"], cwd=tmp_path, env=env, check=True)
    assert activity_anchor_index(tmp_path)["A-01"]["programa"] == "scripts/tool.py"


def test_231y_y06_tipificadas_control_count_and_seven_cell_row(tmp_path: Path) -> None:
    """y06/y06-fila: map counts controls only among TIPIFICADA records."""
    canon, output, _ = _generate(tmp_path)
    lines = [
        _activity_line(identifier="A-01"),
        "followup 1",
        _activity_line(
            identifier="A-02",
            program="scripts/check.py",
            control="scripts/check.py#KEY",
        ),
        "followup 2",
        _activity_line(identifier="A-03"),
        "followup 3",
        _activity_line(
            identifier="A-04",
            state="PARCIAL",
            control="scripts/check.py#KEY",
            debt="WOT-2026-231y",
        ),
        "followup 4",
    ]
    _write_activity_tree(tmp_path, *lines)
    control = tmp_path / "scripts" / "check.py"
    control.parent.mkdir()
    control.write_text("KEY\n", encoding="utf-8", newline="\n")
    generate_views_and_indices(canon_path=canon, output_dir=output)
    content = (output / "ACTIVITY_MAP.md").read_text(encoding="utf-8")
    assert content.count("<!-- TIPIFICADAS: 3; con control: 1 -->") == 1
    assert (
        "| A-02 | derivar el latido | .agent/rules/common/activity.md#ACTIVIDAD: A-02 | TIPIFICADA | scripts/check.py | scripts/check.py#KEY | ninguna |"
        in content
    )


def _write_fixture_tree(root: Path) -> tuple[Path, Path]:
    """Create a small canonical index and its long-form sources.

    Before: ``root`` is an empty temporary directory.
    During: write distinct CO/IM/TR/G rows, one historical row and all source
    files referenced by the canonical index.
    After: return ``(canon_path, sources_dir)`` with UTF-8/LF content.
    """
    sources = root / "sources"
    sources.mkdir()
    for name in ("co.md", "im.md", "tr.md", "global.md", "old.md"):
        (sources / name).write_text(f"ESTADO: VIGENTE\n# {name}\n", encoding="utf-8")

    canon = root / "vuelo_pilares.md"
    canon.write_text(
        "# Índice de pilares\n"
        "| Pilar | Frase | ESTADO | messageId | fuente larga | mecanismo | a quien preguntar | ambito |\n"
        "|---|---|---|---|---|---|---|---|\n"
        f"| P1 | coordinación | RATIFICADA | {MESSAGE_CO} | sources/co.md | m | co | CO |\n"
        f"| P2 | implantación | RATIFICADA | {MESSAGE_IM} | sources/im.md | m | im | IM |\n"
        f"| P3 | triaje | RATIFICADA | {MESSAGE_TR} | sources/tr.md | m | tr | TR |\n"
        f"| P4 | global | RATIFICADA | {MESSAGE_CO} | sources/global.md | m | co | G |\n"
        "| P5 | antigua | SUPERADA |  | sources/old.md | m | co | HISTORICO |\n",
        encoding="utf-8",
        newline="\n",
    )
    return canon, sources


def _view_rows(path: Path) -> list[list[str]]:
    """Parse non-header Markdown rows from one generated view.

    Before: ``path`` points at a generated Markdown view.
    During: discard the digest header and Markdown separator.
    After: return stripped cells for each data row.
    """
    rows: list[list[str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|") or line.startswith("|---"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if cells and cells[0] == "Pilar":
            continue
        rows.append(cells)
    return rows


def _read_markdown_index(path: Path) -> dict[str, object]:
    """Read a generated index stored as Markdown with JSON or table content.

    Before: ``path`` points at one of the generated Markdown indices.
    During: locate a JSON object, or parse a two-column Markdown table.
    After: return the index mapping independently of its Markdown encoding.
    """
    content = path.read_text(encoding="utf-8")
    candidates = [content]
    if "```" in content:
        candidates.extend(
            block.split("\n", 1)[1].rsplit("```", 1)[0]
            for block in content.split("```")
            if block.lstrip().startswith(("json\n", "JSON\n"))
        )
    for candidate in candidates:
        try:
            value = json.loads(candidate.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value

    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in content.splitlines()
        if line.strip().startswith("|")
    ]
    data = [row for row in rows if len(row) >= 2 and set(row[0]) != {"-"}]
    if len(data) < 2:
        raise ValueError(f"no index mapping found in {path}")
    return {
        row[0]: json.loads(row[1]) if row[1].startswith("[") else row[1]
        for row in data[1:]
    }


def _generate(root: Path) -> tuple[Path, Path, dict[str, object]]:
    """Generate the fixture projections and return their paths.

    Before: ``root`` is a temporary directory.
    During: invoke the production generator with the canonical fixture.
    After: return the canon path, output directory and generator result.
    """
    canon, _ = _write_fixture_tree(root)
    output = root / "views"
    result = generate_views_and_indices(canon_path=canon, output_dir=output)
    return canon, output, result


def _619a_tree(root: Path) -> tuple[Path, Path]:
    """Before: receive an empty temporary root.
    During: generate fixtures, then write the five-line activity universe and remote owner.
    After: return the generated canon and output without regenerating them.
    """
    canon, output, _ = _generate(root)
    _write_activity_tree(
        root,
        "# actividades",
        _activity_line(identifier="A-01", name="uno"),
        "procedimiento uno",
        _activity_line(
            identifier="A-02",
            name="dos",
            owner=".agent/rules/common/remoto.md#paso remoto",
        ),
        _activity_line(
            identifier="A-03",
            name="tres",
            state="NO_TIPIFICADA",
            owner="ninguno",
            debt="pendiente",
        ),
    )
    (root / ".agent" / "rules" / "common" / "remoto.md").write_text(
        "cabecera\npaso remoto\n", encoding="utf-8", newline="\n"
    )
    return canon, output


_619A_MAPA_VIEJO = (
    "<!-- ACTIVITY_MAP_GENERATOR: scripts/flight/check_pilares_views_fresh.py -->\n"
    "<!-- ACTIVITY_UNIVERSE: mode=filesystem; files=2 -->\n"
    "<!-- ACTIVITY_SOURCE_SHA256: one hash per file containing an anchor -->\n"
    "<!-- SOURCE_SHA256: .agent/rules/common/activity.md fa993ba36f2afdac1fd9f4f316c628ee80616574d09135bc3341857c9ac26bbd -->\n"
    "<!-- la etiqueta la declara el ancla; la semantica no se comprueba -->\n"
    "<!-- TIPIFICADAS: 2; con control: 0 -->\n"
    "\n"
    "| id | nombre | dueno resuelto | estado | programa | control | deuda |\n"
    "|---|---|---|---|---|---|---|\n"
    "| A-01 | uno | .agent/rules/common/activity.md:3 | TIPIFICADA | ninguno | ninguno | ninguna |\n"
    "| A-02 | dos | .agent/rules/common/remoto.md:2 | TIPIFICADA | ninguno | ninguno | ninguna |\n"
    "| A-03 | tres | ninguno | NO_TIPIFICADA | ninguno | ninguno | pendiente |\n"
)

_619A_MAPA_NUEVO = (
    "<!-- ACTIVITY_MAP_GENERATOR: scripts/flight/check_pilares_views_fresh.py -->\n"
    "<!-- la etiqueta la declara el ancla; la semantica no se comprueba -->\n"
    "<!-- TIPIFICADAS: 2; con control: 0 -->\n"
    "\n"
    "| id | nombre | dueno | estado | programa | control | deuda |\n"
    "|---|---|---|---|---|---|---|\n"
    "| A-01 | uno | .agent/rules/common/activity.md#ACTIVIDAD: A-01 | TIPIFICADA | ninguno | ninguno | ninguna |\n"
    "| A-02 | dos | .agent/rules/common/remoto.md#paso remoto | TIPIFICADA | ninguno | ninguno | ninguna |\n"
    "| A-03 | tres | ninguno | NO_TIPIFICADA | ninguno | ninguno | pendiente |\n"
)


_619A_FRESCO = (0, ["pilares views are fresh"])
_619A_CADUCO = (1, ["activity map: content mismatch"])
_619A_ACTIVIDADES = ".agent/rules/common/activity.md"
_619A_REMOTO = ".agent/rules/common/remoto.md"


def _619a_check_change(
    root: Path, ruta: str, viejo: str, nuevo: str
) -> list[tuple[int, list[str]]]:
    """Before: root is empty; the change is one route, replacement text and new text.
    During: build the tree, generate views, check, change the file and check again.
    After: return both checker results; raise ValueError unless replacement occurs once.
    """
    canon, output = _619a_tree(root)
    generate_views_and_indices(canon, output, root)
    antes = run_pilares_views_fresh_check(root, canon, output)
    target = root / ruta
    if viejo == "":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            target.read_text(encoding="utf-8") + nuevo if target.is_file() else nuevo,
            encoding="utf-8",
            newline="\n",
        )
    else:
        contenido = target.read_text(encoding="utf-8")
        if contenido.count(viejo) != 1:
            raise ValueError(f"expected one occurrence in {ruta}")
        target.write_text(
            contenido.replace(viejo, nuevo), encoding="utf-8", newline="\n"
        )
    despues = run_pilares_views_fresh_check(root, canon, output)
    return [antes, despues]


@pytest.mark.parametrize(
    ("caso", "ruta", "viejo", "nuevo"),
    [
        (
            "local",
            _619A_ACTIVIDADES,
            "# actividades\n",
            "# actividades\nlinea nueva\notra linea nueva\n",
        ),
        (
            "remoto",
            _619A_REMOTO,
            "cabecera\n",
            "cabecera\nlinea nueva\notra linea nueva\n",
        ),
    ],
    ids=["local", "remoto"],
)
def test_619a_m01_moving_lines_keeps_map_fresh(
    tmp_path: Path, caso: str, ruta: str, viejo: str, nuevo: str
) -> None:
    """Before: build the local or remote activity fixture.
    During: insert two lines before an activity anchor or cited remote text.
    After: verify both generated-map checks remain fresh.
    """
    resultado = _619a_check_change(tmp_path, ruta, viejo, nuevo)
    assert resultado == [_619A_FRESCO, _619A_FRESCO], f"m-01 {caso}: {resultado!r}"


def test_619a_m02_other_text_keeps_map_fresh(tmp_path: Path) -> None:
    """Before: build the activity fixture with its generated views.
    During: append a paragraph unrelated to any activity declaration.
    After: verify the map remains fresh before and after the append.
    """
    resultado = _619a_check_change(
        tmp_path,
        _619A_ACTIVIDADES,
        "",
        "\nun parrafo que no es de ninguna actividad\n",
    )
    assert resultado == [_619A_FRESCO, _619A_FRESCO], f"m-02: {resultado!r}"


def test_619a_m03_new_document_keeps_map_fresh(tmp_path: Path) -> None:
    """Before: build the activity fixture with its generated views.
    During: add a new markdown document to the activity universe, without anchors.
    After: verify the generated map remains fresh after the new document.
    """
    resultado = _619a_check_change(tmp_path, "docs/protocol/nuevo.md", "", "# nuevo\n")
    assert resultado == [_619A_FRESCO, _619A_FRESCO], f"m-03: {resultado!r}"


@pytest.mark.parametrize(
    ("caso", "viejo", "nuevo"),
    [
        ("nombre", "A-01 | uno |", "A-01 | uno nuevo |"),
        (
            "estado",
            "uno | TIPIFICADA | dueno=aqui | programa=ninguno | control=ninguno | deuda=ninguna",
            "uno | PARCIAL | dueno=aqui | programa=ninguno | control=ninguno | deuda=pendiente",
        ),
        ("dueno", "remoto.md#paso remoto", "remoto.md#cabecera"),
        (
            "programa",
            "NO_TIPIFICADA | dueno=ninguno | programa=ninguno",
            "NO_TIPIFICADA | dueno=ninguno | programa=sources/co.md",
        ),
        (
            "control",
            "control=ninguno | deuda=pendiente",
            "control=sources/co.md#VIGENTE | deuda=pendiente",
        ),
        ("deuda", "deuda=pendiente", "deuda=WOT-2026-619a"),
        (
            "sin_ancla",
            _activity_line(
                identifier="A-03",
                name="tres",
                state="NO_TIPIFICADA",
                owner="ninguno",
                debt="pendiente",
            )
            + "\n",
            "",
        ),
    ],
    ids=["nombre", "estado", "dueno", "programa", "control", "deuda", "sin_ancla"],
)
def test_619a_m04_activity_change_makes_map_stale(
    tmp_path: Path, caso: str, viejo: str, nuevo: str
) -> None:
    """Before: build the local and remote activity fixture.
    During: change one activity contract field or remove its anchor.
    After: verify only the post-change map check reports content mismatch.
    """
    resultado = _619a_check_change(tmp_path, _619A_ACTIVIDADES, viejo, nuevo)
    assert resultado == [_619A_FRESCO, _619A_CADUCO], f"m-04 {caso}: {resultado!r}"


@pytest.mark.parametrize(
    ("caso", "viejo", "nuevo", "veces"),
    [
        ("falta", "paso remoto\n", "paso distinto\n", 0),
        ("se_repite", "", "paso remoto otra vez\n", 2),
    ],
    ids=["falta", "se_repite"],
)
def test_619a_m05_cited_text_missing_or_repeated_is_r3(
    tmp_path: Path, caso: str, viejo: str, nuevo: str, veces: int
) -> None:
    """Before: build the remote-owner activity fixture.
    During: remove or duplicate the cited remote owner text.
    After: verify R3 reports the exact observed line count.
    """
    resultado = _619a_check_change(tmp_path, _619A_REMOTO, viejo, nuevo)
    esperado = [
        _619A_FRESCO,
        (
            1,
            [
                f"activity map: R3 at .agent/rules/common/activity.md:4: A-02: remote owner text starts {veces} lines"
            ],
        ),
    ]
    assert resultado == esperado, f"m-05 {caso}: {resultado!r}"


@pytest.mark.parametrize(
    ("caso", "identificador", "esperada"),
    [
        (
            "local",
            "A-01",
            "| A-01 | uno | .agent/rules/common/activity.md#ACTIVIDAD: A-01 | TIPIFICADA | ninguno | ninguno | ninguna |",
        ),
        (
            "remota",
            "A-02",
            "| A-02 | dos | .agent/rules/common/remoto.md#paso remoto | TIPIFICADA | ninguno | ninguno | ninguna |",
        ),
        (
            "ninguno",
            "A-03",
            "| A-03 | tres | ninguno | NO_TIPIFICADA | ninguno | ninguno | pendiente |",
        ),
    ],
    ids=["local", "remota", "ninguno"],
)
def test_619a_m06_rows_cite_by_text(
    tmp_path: Path, caso: str, identificador: str, esperada: str
) -> None:
    """Before: build the three activity fixture records.
    During: generate the activity map and select one identifier row.
    After: verify each row cites the configured text rather than a line number.
    """
    canon, output = _619a_tree(tmp_path)
    generate_views_and_indices(canon, output, tmp_path)
    fila = next(
        line
        for line in (output / "ACTIVITY_MAP.md")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.startswith(f"| {identificador} |")
    )
    assert fila == esperada, f"m-06 {caso}: {fila}"


def test_619a_m06_whole_map_is_written(tmp_path: Path) -> None:
    """Before: build the complete activity fixture.
    During: generate all views and read the complete activity map.
    After: verify the written map equals the literal new-format contract.
    """
    canon, output = _619a_tree(tmp_path)
    generate_views_and_indices(canon, output, tmp_path)
    contenido = (output / "ACTIVITY_MAP.md").read_text(encoding="utf-8")
    assert contenido == _619A_MAPA_NUEVO, f"m-06 entero: {contenido!r}"


@pytest.mark.parametrize(
    ("caso", "mapa"),
    [
        ("editado", _619A_MAPA_NUEVO.replace("| uno |", "| uno editado |")),
        ("formato_viejo", _619A_MAPA_VIEJO),
    ],
    ids=["editado", "formato_viejo"],
)
def test_619a_m07_edited_or_old_map_is_rejected(
    tmp_path: Path, caso: str, mapa: str
) -> None:
    """Before: build the activity fixture; its map does not describe these activities yet.
    During: replace the map with edited content or the retired old format.
    After: verify the production checker rejects both stale maps.
    """
    canon, output = _619a_tree(tmp_path)
    (output / "ACTIVITY_MAP.md").write_text(mapa, encoding="utf-8", newline="\n")
    resultado = run_pilares_views_fresh_check(tmp_path, canon, output)
    assert resultado == _619A_CADUCO, f"m-07 {caso}: {resultado!r}"


def test_619a_m10_index_keeps_dueno_and_adds_cita(tmp_path: Path) -> None:
    """Before: build local, remote and untyped activity anchors.
    During: read the production activity index and project owner fields.
    After: verify line owners remain and textual citations are added.
    """
    _619a_tree(tmp_path)
    indice = activity_anchor_index(tmp_path)
    resultado = {
        clave: (registro["dueno"], registro.get("cita"))
        for clave, registro in indice.items()
    }
    assert resultado == {
        "A-01": (
            ".agent/rules/common/activity.md:3",
            ".agent/rules/common/activity.md#ACTIVIDAD: A-01",
        ),
        "A-02": (
            ".agent/rules/common/remoto.md:2",
            ".agent/rules/common/remoto.md#paso remoto",
        ),
        "A-03": ("ninguno", "ninguno"),
    }, f"m-10: {resultado!r}"


def test_m02_generates_only_co_im_tr_views(tmp_path: Path) -> None:
    """m-02: generate CO, IM and TR views, never G or SUP views."""
    _, output, _ = _generate(tmp_path)

    assert {path.name for path in output.glob("*.md")} >= set(VIEW_FILES.values())
    assert not (output / "g.md").exists()
    assert not (output / "sup.md").exists()


def test_simple_external_sources_are_optional_and_flight_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v-01/v-04: absent simple sources are stable with or without FLIGHT_DIR."""
    monkeypatch.delenv("FLIGHT_DIR", raising=False)
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))
    canon = ROOT / ".agent" / "rules" / "common" / "vuelo_pilares.md"
    rows = _load_rows(canon)
    simple = [
        row["source"].split(";", 1)[0].strip()
        for row in rows
        if "/" not in row["source"].split(";", 1)[0]
        and "\\" not in row["source"].split(";", 1)[0]
        and not row["source"].lower().startswith("sin_fichero:")
    ]
    assert len(rows) == 43
    assert len(simple) == 33
    first = tmp_path / "without-flight"
    generate_views_and_indices(canon, first, ROOT)

    flight = tmp_path / "flight"
    flight.mkdir()
    for primary in simple:
        (flight / primary).write_text("external\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("FLIGHT_DIR", str(flight))
    second = tmp_path / "with-flight"
    generate_views_and_indices(canon, second, ROOT)

    assert {path.name: path.read_bytes() for path in first.iterdir()} == {
        path.name: path.read_bytes() for path in second.iterdir()
    }


def test_clean_copy_without_flight_folders_is_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v-05: the real generated projection is fresh without flight folders."""
    monkeypatch.delenv("FLIGHT_DIR", raising=False)
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))

    code, messages = run_pilares_views_fresh_check(project_root=ROOT)

    assert code == 0
    assert messages == ["pilares views are fresh"]


@pytest.mark.parametrize(
    ("mutate", "label"),
    [
        (lambda output: (output / "unexpected.md").write_text("x\n"), "output set"),
        (
            lambda output: (output / VIEW_FILES["CO"]).write_text(
                (output / VIEW_FILES["CO"]).read_text(encoding="utf-8") + "x\n",
                encoding="utf-8",
                newline="\n",
            ),
            "view vista_CO.md",
        ),
        (
            lambda output: (output / MESSAGE_INDEX_FILE).write_text(
                "broken\n", encoding="utf-8", newline="\n"
            ),
            "message index",
        ),
        (
            lambda output: (output / SOURCE_INDEX_FILE).write_text(
                "| Pilar | fuente larga |\n|---|---|\n| P1 | sources/missing.md |\n",
                encoding="utf-8",
                newline="\n",
            ),
            "source index",
        ),
        (
            lambda output: (output / ALIAS_INDEX_FILE).write_text(
                "broken\n", encoding="utf-8", newline="\n"
            ),
            "alias ids",
        ),
        (
            lambda output: (output / "ACTIVITY_MAP.md").write_text(
                (output / "ACTIVITY_MAP.md").read_text(encoding="utf-8") + "x\n",
                encoding="utf-8",
                newline="\n",
            ),
            "activity map",
        ),
    ],
)
def test_named_freshness_diagnostic_identifies_failed_check(
    tmp_path: Path, mutate, label: str
) -> None:
    """v-02: each named freshness class is exposed by the CLI diagnostic."""
    _, output, _ = _generate(tmp_path)
    mutate(output)
    code, messages = run_pilares_views_fresh_check(output_dir=output)
    assert code == 1
    assert any(label in message for message in messages)


def test_m03_views_have_role_plus_global_rows_and_canon_sha(tmp_path: Path) -> None:
    """m-03: each view contains its scope plus G and no HISTORICO row."""
    canon, output, _ = _generate(tmp_path)
    digest = hashlib.sha256(canon.read_bytes()).hexdigest()

    for role, filename in VIEW_FILES.items():
        view = output / filename
        assert digest in "\n".join(view.read_text(encoding="utf-8").splitlines()[:3])
        rows = _view_rows(view)
        assert {row[-1] for row in rows} <= {role, "G"}
        assert all(row[-1] != "HISTORICO" for row in rows)
        assert {row[0] for row in rows} == {
            "P4",
            f"P{1 + (role == 'IM') + 2 * (role == 'TR')}",
        }


def test_m04_guard_compares_sha_and_fails_closed(tmp_path: Path) -> None:
    """m-04: a digest mismatch produces a non-zero guard result."""
    canon, output, _ = _generate(tmp_path)
    view = output / VIEW_FILES["CO"]
    view.write_text(
        view.read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
        newline="\n",
    )

    assert verify_views_fresh(canon_path=canon, output_dir=output) is False
    assert run_pilares_views_fresh_check(canon_path=canon, output_dir=output) != 0


def test_m05_hand_edited_view_is_rejected(tmp_path: Path) -> None:
    """m-05: changing one generated cell is not accepted as fresh."""
    canon, output, _ = _generate(tmp_path)
    view = output / VIEW_FILES["CO"]
    view.write_text(
        view.read_text(encoding="utf-8").replace(
            "coordinación", "coordinación editada"
        ),
        encoding="utf-8",
        newline="\n",
    )

    assert verify_views_fresh(canon_path=canon, output_dir=output) is False


def test_m08_message_id_index_points_every_ratified_row_to_pillar(
    tmp_path: Path,
) -> None:
    """m-08: every RATIFICADA UUID is indexed with its pillar id."""
    _, output, result = _generate(tmp_path)
    index_path = output / MESSAGE_INDEX_FILE
    index = _read_markdown_index(index_path)
    assert index[MESSAGE_CO] == ["P1", "P4"] or index[MESSAGE_CO] == ["P4", "P1"]
    assert index[MESSAGE_IM] == ["P2"]
    assert index[MESSAGE_TR] == ["P3"]
    assert result is not None


def test_m09_source_index_requires_existing_long_sources(tmp_path: Path) -> None:
    """m-09: source index creation succeeds only for existing paths."""
    canon, output, _ = _generate(tmp_path)
    source_index = _read_markdown_index(output / SOURCE_INDEX_FILE)
    assert all((canon.parent / path).exists() for path in source_index.values())

    (canon.parent / "sources" / "im.md").unlink()
    with pytest.raises((FileNotFoundError, ValueError)):
        generate_views_and_indices(canon_path=canon, output_dir=tmp_path / "broken")


def test_m09_missing_long_source_diagnostic_names_source_index(tmp_path: Path) -> None:
    """v-03: a missing repository source stays fatal and is named by --check."""
    canon, output, _ = _generate(tmp_path)
    (canon.parent / "sources" / "im.md").unlink()
    code, messages = run_pilares_views_fresh_check(canon_path=canon, output_dir=output)
    assert code == 1
    assert any(
        "source index: source file not found: sources/im.md" in message
        for message in messages
    )


@pytest.mark.parametrize(
    "alias_map, alias",
    [
        ({"co": "CO", "coord": "CO", "CO": "CO"}, "co"),
        ({"co": "missing"}, "co"),
        ({"co": "im", "im": "co"}, "co"),
    ],
)
def test_m12_alias_resolution_fails_closed(
    alias_map: dict[str, str], alias: str, tmp_path: Path
) -> None:
    """m-12: ambiguous, absent and circular aliases are rejected."""
    _, output, _ = _generate(tmp_path)
    assert (output / ALIAS_INDEX_FILE).exists()
    with pytest.raises((KeyError, ValueError)):
        resolve_alias(alias, alias_map)


def test_m16_rollback_restores_originals_and_manifest_hashes(tmp_path: Path) -> None:
    """m-16: rollback restores bytes whose hashes match the manifest."""
    canon, output, _ = _generate(tmp_path)
    originals = tmp_path / "originals"
    originals.mkdir()
    original = originals / VIEW_FILES["CO"]
    original.write_bytes((output / VIEW_FILES["CO"]).read_bytes())
    manifest = {
        "files": {VIEW_FILES["CO"]: hashlib.sha256(original.read_bytes()).hexdigest()}
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
    (output / VIEW_FILES["CO"]).write_text("mutated\n", encoding="utf-8", newline="\n")

    views_fresh.rollback_views(
        output_dir=output, originals_dir=originals, manifest_path=manifest_path
    )

    assert (
        hashlib.sha256((output / VIEW_FILES["CO"]).read_bytes()).hexdigest()
        == manifest["files"][VIEW_FILES["CO"]]
    )
    assert canon.exists()


def test_mutant_m02_creating_g_view_is_rejected(tmp_path: Path) -> None:
    """mutation m-02: a forbidden G view violates the generated surface."""
    canon, output, _ = _generate(tmp_path)
    (output / "g.md").write_text("forbidden\n", encoding="utf-8", newline="\n")
    assert run_pilares_views_fresh_check(canon_path=canon, output_dir=output) != 0


def test_mutant_m03_historico_row_is_rejected(tmp_path: Path) -> None:
    """mutant m-03: inserting HISTORICO into a view must fail freshness."""
    canon, output, _ = _generate(tmp_path)
    view = output / VIEW_FILES["CO"]
    view.write_text(
        view.read_text(encoding="utf-8")
        + "| P5 | antigua | SUPERADA |  | old.md | m | co | HISTORICO |\n",
        encoding="utf-8",
        newline="\n",
    )
    assert verify_views_fresh(canon_path=canon, output_dir=output) is False


def test_mutant_m08_dropping_message_id_index_entry_is_rejected(tmp_path: Path) -> None:
    """mutant m-08: omitting a RATIFICADA UUID breaks the index contract."""
    canon, output, _ = _generate(tmp_path)
    index_path = output / MESSAGE_INDEX_FILE
    index = _read_markdown_index(index_path)
    del index[MESSAGE_TR]
    index_path.write_text(json.dumps(index), encoding="utf-8", newline="\n")
    assert verify_views_fresh(canon_path=canon, output_dir=output) is False


def test_mutant_m09_broken_source_path_is_rejected(tmp_path: Path) -> None:
    """mutant m-09: a source index pointing outside the tree fails closed."""
    canon, output, _ = _generate(tmp_path)
    source_index_path = output / SOURCE_INDEX_FILE
    source_index = _read_markdown_index(source_index_path)
    source_index["P1"] = "sources/missing.md"
    source_index_path.write_text(
        json.dumps(source_index), encoding="utf-8", newline="\n"
    )
    assert verify_views_fresh(canon_path=canon, output_dir=output) is False


def test_mutant_m12_alias_cycle_is_rejected(tmp_path: Path) -> None:
    """mutant m-12: a two-node alias cycle cannot resolve."""
    _, output, _ = _generate(tmp_path)
    assert (output / ALIAS_INDEX_FILE).exists()
    with pytest.raises((KeyError, ValueError)):
        resolve_alias("co", {"co": "im", "im": "co"})


def test_mutant_m16_wrong_rollback_hash_is_rejected(tmp_path: Path) -> None:
    """mutant m-16: restoring bytes different from the manifest must fail."""
    _, output, _ = _generate(tmp_path)
    originals = tmp_path / "originals"
    originals.mkdir()
    (originals / VIEW_FILES["CO"]).write_text("wrong\n", encoding="utf-8", newline="\n")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({"files": {VIEW_FILES["CO"]: "0" * 64}}),
        encoding="utf-8",
        newline="\n",
    )

    with pytest.raises((ValueError, RuntimeError)):
        views_fresh.rollback_views(
            output_dir=output, originals_dir=originals, manifest_path=manifest_path
        )


def test_m04_mutating_canon_byte_without_regenerating_fails_check(
    tmp_path: Path,
) -> None:
    """Mutating one byte of the canon without regenerating views makes check fail."""
    canon, output, _ = _generate(tmp_path)
    canon.write_text(
        canon.read_text(encoding="utf-8") + "\n<!-- mutant -->\n",
        encoding="utf-8",
        newline="\n",
    )
    assert verify_views_fresh(canon_path=canon, output_dir=output) is False
    rc, _ = run_pilares_views_fresh_check(canon_path=canon, output_dir=output)
    assert rc != 0


def test_m06_guard_is_wired_in_prepush_and_integrate_ticket() -> None:
    """Verify check_pilares_views_fresh is wired in prepush_check and integrate_ticket (m-06)."""
    import scripts.check_guard_wiring as cgw

    edges = cgw.wiring_edges(cgw.MOTOR_ROOT)
    guard_edges = edges.get("check_pilares_views_fresh", set())
    assert "scripts/prepush_check.py" in guard_edges
    assert "scripts/flight/integrate_ticket.py" in guard_edges


def test_mutant_m06_removing_call_in_prepush_puts_wiring_in_red() -> None:
    """Mutant m-06: removing the call in a prepush_check copy puts check_guard_wiring in red."""
    import scripts.check_guard_wiring as cgw

    prepush = (cgw.MOTOR_ROOT / "scripts" / "prepush_check.py").read_text(
        encoding="utf-8"
    )
    assert "check_pilares_views_fresh" in prepush
    mutated = prepush.replace(
        "check_pilares_views_fresh", "check_unrelated_views_fresh"
    )
    invocations = [base for base, _ln in cgw._python_invocations(mutated)]
    assert "check_pilares_views_fresh.py" not in invocations


def test_literal_pipe_in_canon_cell_fails_load_rows(tmp_path: Path) -> None:
    """A literal pipe within any canon cell breaks the 8-column invariant and fails closed with ValueError."""
    canon = tmp_path / "vuelo_pilares.md"
    canon.write_text(
        "| Pilar | Frase | Estado | messageId | Fuente | Mecanismo | A quien preguntar | Ambito |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| P1 | regla | con | pipe | RATIFICADA | c38d20f3-796a-4f56-ae3d-50c09952ce25 | f.md | m.py | CO | G |\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(
        ValueError, match="canonical pillar rows must have eight columns"
    ):
        _load_rows(canon)

    # Also directly verify _cells splits on literal pipe without escape support
    line = "| P1 | regla | con | pipe |"
    assert len(_cells(line)) == 4


def test_104y_y08_runtime_folders_are_lazy_and_once_per_execution(
    tmp_path: Path, monkeypatch
) -> None:
    """y-08: runtime folders are loaded once only after the first unresolved row."""
    monkeypatch.delenv("FLIGHT_DIR", raising=False)
    flight = tmp_path / "runtime-flight"
    flight.mkdir()
    for name in ("one.md", "two.md", "three.md"):
        (flight / name).write_text(name, encoding="utf-8", newline="\n")
    rows = [
        {"pillar": "P1", "source": "one.md"},
        {"pillar": "P2", "source": "two.md"},
        {"pillar": "P3", "source": "three.md"},
        {"pillar": "P4", "source": "absent"},
    ]
    calls = []

    def spy(_root: Path) -> list[Path]:
        calls.append(True)
        return [flight]

    monkeypatch.setattr(views_fresh, "_flight_runtime_folders", spy)
    views_fresh._source_index(rows, tmp_path)
    assert len(calls) == 1
    views_fresh._source_index(rows, tmp_path)
    assert len(calls) == 2

    empty_calls = []

    def empty_spy(_root: Path) -> list[Path]:
        empty_calls.append(True)
        return []

    monkeypatch.setattr(views_fresh, "_flight_runtime_folders", empty_spy)
    absent_rows = [
        {"pillar": "P1", "source": "missing-one"},
        {"pillar": "P2", "source": "missing-two"},
        {"pillar": "P3", "source": "missing-three"},
    ]
    views_fresh._source_index(absent_rows, tmp_path)
    assert len(empty_calls) == 1
    views_fresh._source_index(absent_rows, tmp_path)
    assert len(empty_calls) == 2


def test_104y_y08b_resolved_rows_skip_runtime_folder_search(
    tmp_path: Path, monkeypatch
) -> None:
    """y-08b: tree, FLIGHT_DIR and sin_fichero rows need no runtime scan."""
    flight = tmp_path / "flight-dir"
    flight.mkdir()
    (tmp_path / "tree.md").write_text("tree", encoding="utf-8", newline="\n")
    (flight / "env.md").write_text("env", encoding="utf-8", newline="\n")
    monkeypatch.setenv("FLIGHT_DIR", str(flight))
    calls = []
    monkeypatch.setattr(
        views_fresh,
        "_flight_runtime_folders",
        lambda _root: calls.append(True) or [],
    )

    rows = [
        {"pillar": "P1", "source": "tree.md"},
        {"pillar": "P2", "source": "env.md"},
        {"pillar": "P3", "source": "sin_fichero: no aplica"},
    ]
    assert views_fresh._source_index(rows, tmp_path) == {
        "P1": "tree.md",
        "P2": "env.md",
        "P3": "sin_fichero: no aplica",
    }
    assert calls == []


def test_104y_y09_find_source_file_preserves_all_search_locations(
    tmp_path: Path, monkeypatch
) -> None:
    """y-09: source lookup order is tree, FLIGHT_DIR, then ordered folders."""
    flight_dir = tmp_path / "flight-dir"
    flight_diseno = flight_dir / "diseno"
    folder_one = tmp_path / "folder-one"
    folder_one_diseno = folder_one / "diseno"
    folder_two = tmp_path / "folder-two"
    for folder in (
        flight_dir,
        flight_diseno,
        folder_one,
        folder_one_diseno,
        folder_two,
    ):
        folder.mkdir(parents=True, exist_ok=True)
    locations = [
        tmp_path / "same.md",
        flight_dir / "same.md",
        flight_diseno / "same.md",
        folder_one / "same.md",
        folder_one_diseno / "same.md",
        folder_two / "same.md",
    ]
    for location in locations:
        location.write_text(location.as_posix(), encoding="utf-8", newline="\n")
    monkeypatch.setenv("FLIGHT_DIR", str(flight_dir))
    monkeypatch.setattr(
        views_fresh,
        "_flight_runtime_folders",
        lambda _root: [folder_one, folder_two],
    )

    for location in locations:
        assert views_fresh._find_source_file("same.md", tmp_path) == location
        location.unlink()
    assert views_fresh._find_source_file("same.md", tmp_path) is None


def test_104y_y09b_flight_dir_hit_skips_runtime_folder_search(
    tmp_path: Path, monkeypatch
) -> None:
    """y-09b: a FLIGHT_DIR hit does not invoke the neighboring-folder scan."""
    flight_dir = tmp_path / "flight-dir"
    flight_dir.mkdir()
    (flight_dir / "same.md").write_text("env", encoding="utf-8", newline="\n")
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "same.md").write_text("neighbor", encoding="utf-8", newline="\n")
    monkeypatch.setenv("FLIGHT_DIR", str(flight_dir))
    calls = []
    monkeypatch.setattr(
        views_fresh,
        "_flight_runtime_folders",
        lambda _root: calls.append(True) or [folder],
    )

    assert views_fresh._source_index(
        [{"pillar": "P1", "source": "same.md"}], tmp_path
    ) == {"P1": "same.md"}
    assert calls == []


def _231z_git_env(config_path: Path) -> dict[str, str]:
    """Return the isolated Git environment used by the 231z toy repository."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and key != "FLIGHT_DIR"
    } | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(config_path)}


def _231z_git(
    root: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess:
    """Run one isolated Git command with the toy repository as its cwd."""
    git_executable = shutil.which("git") or "git"
    return subprocess.run(
        [git_executable, *args], cwd=root, env=env, capture_output=True, check=True
    )


def _231z_sources() -> tuple[bytes, bytes, bytes, bytes]:
    """Build the real, old-format and equal historical checker sources."""
    real = Path(views_fresh.__file__).read_bytes().replace(b"\r\n", b"\n")
    marker = b"ACTIVITY_MAP_GENERATOR"
    assert real.count(marker) == 1
    old = real.replace(marker, b"ACTIVITY_MAP_GENERATOR_OLD", 1)
    equal = real + b"\n# equal historical checker\n"
    equal_two = equal + b"# another equal historical checker\n"
    return real, old, equal, equal_two


def _puente_toy(
    tmp_path: Path,
    history: list[bytes | None],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, dict[str, str], bytes, bytes, bytes, bytes]:
    """Create a Git toy with historical checker commits and fresh real views."""
    for key in list(os.environ):
        if key.startswith("GIT_") or key == "FLIGHT_DIR":
            monkeypatch.delenv(key, raising=False)
    root = tmp_path / "toy"
    root.mkdir()
    config = tmp_path / "empty-git-config"
    config.write_bytes(b"")
    env = _231z_git_env(config)
    _231z_git(root, env, "init", "-q")
    _write_fixture_tree(root)
    _write_activity_tree(root, _activity_line(), "followup")
    canon = root / "vuelo_pilares.md"
    canon.rename(root / ".agent" / "rules" / "common" / "vuelo_pilares.md")
    checker = root / views_fresh._PILARES_CHECKER_PATH
    real, old, equal, equal_two = _231z_sources()
    for source in history:
        checker.parent.mkdir(parents=True, exist_ok=True)
        if source is None:
            if checker.exists():
                checker.unlink()
        else:
            checker.write_bytes(source)
        _231z_git(root, env, "add", "-A")
        _231z_git(
            root,
            env,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "--allow-empty",
            "-m",
            "history",
        )
    checker.parent.mkdir(parents=True, exist_ok=True)
    checker.write_bytes(real)
    _231z_git(root, env, "add", "-A")
    generate_views_and_indices(project_root=root)
    _231z_git(root, env, "add", "-A")
    assert run_pilares_views_fresh_check(root)[0] == 0
    return root, env, real, old, equal, equal_two


def _tempdir_vacio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point tempfile's base at an empty directory outside the toy."""
    empty = tmp_path / "empty-tempdir"
    empty.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(empty))
    return empty


def _231z_commit_tree(
    root: Path, env: dict[str, str], tree: str, parents: tuple[str, ...]
) -> str:
    """Create a deterministic toy merge commit and return its object id."""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit-tree",
            tree,
            *[item for parent in parents for item in ("-p", parent)],
        ],
        cwd=root,
        env=env,
        input=b"merge\n",
        capture_output=True,
        check=True,
    )
    return result.stdout.decode().strip()


def _231z_bridge_lines(messages: list[str]) -> list[str]:
    """Extract the numbered bridge instructions after removing indentation."""
    text = "\n".join(messages)
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith(("1.", "2.", "3."))
    ]


@pytest.mark.parametrize("source_kind", ["old", "dataclass", "empty"])
def test_231z_z01_missing_bridge_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_kind: str
) -> None:
    """z-01 DoD: Before old HEAD; During parent check; After bridge diagnostics are exact."""
    _, old, _, _ = _231z_sources()
    if source_kind == "old":
        source = old
    elif source_kind == "dataclass":
        source = old + (
            b"\nfrom dataclasses import dataclass\n"
            b"@dataclass\nclass Extra:\n    field: str\n"
        )
    else:
        source = b"def run_pilares_views_fresh_check(root):\n    return (1, [])\n"
    root, _, _, _, _, _ = _puente_toy(tmp_path, [source], monkeypatch)
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 1 and "falta el commit puente" in text
    assert "regeneralas" not in text
    assert [line.split(maxsplit=1)[0] for line in _231z_bridge_lines(messages)] == [
        "1.",
        "2.",
        "3.",
    ]
    assert "28d2a89b0" in text and "e9ec815e1" in text
    if source_kind != "empty":
        assert "activity map: content mismatch" in text
    assert "historical_pilares_views_checker" not in sys.modules


def test_231z_z01_checker_uses_running_module_for_other_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z-01 DoD: Before another root has old bytes; During live check; After bridge is required."""
    _, old, _, _ = _231z_sources()
    root, _, _, _, _, _ = _puente_toy(tmp_path, [old], monkeypatch)
    (root / views_fresh._PILARES_CHECKER_PATH).write_bytes(old)
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 1 and "falta el commit puente" in text


@pytest.mark.parametrize("history_kind", ["one", "two", "missing-parent"])
def test_231z_z02_equal_checker_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history_kind: str
) -> None:
    """z-02 DoD: Before equal checker history; During comparison; After no warning."""
    _, _, equal, equal_two = _231z_sources()
    history = {
        "one": [equal],
        "two": [equal_two, equal],
        "missing-parent": [None, equal],
    }[history_kind]
    root, _, _, _, _, _ = _puente_toy(tmp_path, history, monkeypatch)
    code, messages = views_fresh.check_parent_views(root)
    assert code == 0 and "AVISO" not in "\n".join(messages)


def test_231z_z03_bridge_warning_mentions_amend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z-03 DoD: Before bridge history; During parent comparison; After warning names amend."""
    _, old, equal, _ = _231z_sources()
    root, _, _, _, _, _ = _puente_toy(tmp_path, [old, equal], monkeypatch)
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 0 and "AVISO" in text and "puente" in text and "--amend" in text
    assert "activity map: content mismatch" in text


@pytest.mark.parametrize("parents", [("old", "equal"), ("equal", "old")])
def test_231z_z03_merge_parent_order_controls_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parents: tuple[str, str]
) -> None:
    """z-03 DoD: Before merge parents; During first-parent comparison; After order controls AVISO."""
    _, old, equal, _ = _231z_sources()
    root, env, _, _, _, _ = _puente_toy(tmp_path, [old, equal], monkeypatch)
    first = _231z_git(root, env, "rev-parse", "HEAD^").stdout.decode().strip()
    second = _231z_git(root, env, "rev-parse", "HEAD").stdout.decode().strip()
    trees = {
        "old": _231z_git(root, env, "rev-parse", f"{first}^{{tree}}")
        .stdout.decode()
        .strip(),
        "equal": _231z_git(root, env, "rev-parse", f"{second}^{{tree}}")
        .stdout.decode()
        .strip(),
    }
    merge = _231z_commit_tree(
        root,
        env,
        trees["equal"],
        tuple({"old": first, "equal": second}[item] for item in parents),
    )
    _231z_git(root, env, "update-ref", "HEAD", merge)
    code, messages = views_fresh.check_parent_views(root)
    if parents == ("old", "equal"):
        assert code == 0 and "AVISO" in "\n".join(messages)
    else:
        assert code == 0 and "AVISO" not in "\n".join(messages)


def test_231z_z04_amend_warning_when_head_matches_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z-04 DoD: Before HEAD equals tree; During parent check; After warning remains."""
    real, old, _, _ = _231z_sources()
    root, env, _, _, _, _ = _puente_toy(tmp_path, [old, real], monkeypatch)
    assert (
        _231z_git(root, env, "show", f"HEAD:{views_fresh._PILARES_CHECKER_PATH}").stdout
        == real
    )
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 0 and "AVISO" in text and "activity map: content mismatch" in text


def test_231z_z05a_stale_old_views_precede_bridge_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z-05 DoD: Before old-format views; During own check; After regeneration is required."""
    _, old, _, _ = _231z_sources()
    root, _, _, _, _, _ = _puente_toy(tmp_path, [old], monkeypatch)
    old_copy = tmp_path / "old-checker.py"
    old_copy.write_bytes(old)
    generated = subprocess.run(
        [
            sys.executable,
            "-B",
            str(old_copy),
            "--generate",
            "--project-root",
            str(root),
        ],
        capture_output=True,
        check=False,
    )
    assert generated.returncode == 0
    activity = root / "prompts" / "vuelo_pilares_views" / "ACTIVITY_MAP.md"
    assert (
        activity.read_text(encoding="utf-8").count("ACTIVITY_MAP_GENERATOR_OLD:") == 1
    )
    accepted = subprocess.run(
        [sys.executable, "-B", str(old_copy), "--check", "--project-root", str(root)],
        capture_output=True,
        check=False,
    )
    assert accepted.returncode == 0
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 1 and "regeneralas con --generate" in text
    assert "activity map: content mismatch" in text and "puente" not in text


def test_231z_z05b_hand_edited_view_precedes_bridge_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z-05 DoD: Before a real checker and edited view; During own check; After regeneration is required."""
    real, _, _, _ = _231z_sources()
    root, _, _, _, _, _ = _puente_toy(tmp_path, [real], monkeypatch)
    activity = root / "prompts" / "vuelo_pilares_views" / "ACTIVITY_MAP.md"
    activity.write_text(
        activity.read_text(encoding="utf-8") + "extra\n",
        encoding="utf-8",
        newline="\n",
    )
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 1 and "regeneralas con --generate" in text
    assert "activity map: content mismatch" in text and "puente" not in text


_Z06_CASES = [
    (b"def run_pilares_views_fresh_check(:\n", "SyntaxError"),
    (b"raise RuntimeError('carga-rota')\n", "carga-rota"),
    (b"raise SystemExit('carga-salida')\n", "carga-salida"),
    (b"def other(root):\n    return (0, [])\n", "run_pilares_views_fresh_check"),
    (
        b"def run_pilares_views_fresh_check(root):\n    raise RuntimeError('boom-ejecucion')\n",
        "boom-ejecucion",
    ),
    (
        b"def run_pilares_views_fresh_check(root):\n    raise SystemExit('salida-ejecucion')\n",
        "salida-ejecucion",
    ),
    (b"def run_pilares_views_fresh_check(root):\n    return None\n", "TypeError"),
]


@pytest.mark.parametrize(
    "source,cause", _Z06_CASES, ids=[cause for _, cause in _Z06_CASES]
)
def test_231z_z06_broken_historical_checker_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: bytes, cause: str
) -> None:
    """z-06 DoD: Before broken historical checker; During guarded execution; After exact cause is a warning."""
    empty = _tempdir_vacio(tmp_path, monkeypatch)
    root, _, _, _, _, _ = _puente_toy(tmp_path, [source], monkeypatch)
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 0 and "AVISO" in text and cause in text
    assert not list(empty.iterdir())


def test_231z_z06_execution_failure_in_head_parent_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z-06 DoD: Before executable broken HEAD^; During historical execution; After HEAD^ cause warns."""
    _, _, equal, _ = _231z_sources()
    boom = b"def run_pilares_views_fresh_check(root):\n    raise RuntimeError('boom-ejecucion')\n"
    root, _, _, _, _, _ = _puente_toy(tmp_path, [boom, equal], monkeypatch)
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert (
        code == 0 and "AVISO" in text and "HEAD^" in text and "boom-ejecucion" in text
    )


def test_231z_z06_missing_blob_warns_with_git_show_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z-06 DoD: Before missing checker blob; During Git read; After git show failure warns."""
    _, old, _, _ = _231z_sources()
    root, env, _, _, _, _ = _puente_toy(tmp_path, [old], monkeypatch)
    blob = (
        _231z_git(root, env, "rev-parse", f"HEAD:{views_fresh._PILARES_CHECKER_PATH}")
        .stdout.decode()
        .strip()
    )
    object_path = root / ".git" / "objects" / blob[:2] / blob[2:]
    object_path.chmod(0o666)
    object_path.unlink()
    code, messages = views_fresh.check_parent_views(root)
    text = "\n".join(messages)
    assert code == 0 and "AVISO" in text and "git show failed" in text


@pytest.mark.parametrize("history", [[], [None]], ids=["empty", "missing"])
def test_231z_z07_without_parent_checker_is_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: list[bytes | None]
) -> None:
    """z-07 DoD: Before no parent checker; During comparison; After rc zero without warning."""
    root, _, _, _, _, _ = _puente_toy(tmp_path, history, monkeypatch)
    code, messages = views_fresh.check_parent_views(root)
    assert code == 0 and "AVISO" not in "\n".join(messages)


def test_231z_z08_precommit_hook_contract() -> None:
    """z-08 DoD: Before real hook config; During YAML parsing; After exact hook contract."""
    config = yaml.safe_load(
        (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hooks = [
        hook
        for repo in config["repos"]
        for hook in repo["hooks"]
        if hook["id"] == "check-views-parent"
    ]
    assert len(hooks) == 1
    hook = hooks[0]
    assert (
        hook["entry"]
        == "uv run python scripts/flight/check_pilares_views_fresh.py --check-parent"
    )
    assert hook["stages"] == ["pre-commit"] and hook["verbose"] is True
    assert hook["pass_filenames"] is False and hook["language"] == "system"
    pattern = re.compile(hook["files"])
    assert pattern.search("scripts/flight/check_pilares_views_fresh.py")
    assert not any(
        pattern.search(path)
        for path in (
            "scripts/flight/integrate_ticket.py",
            "x/scripts/flight/check_pilares_views_fresh.py",
            "scripts/flight/check_pilares_views_fresh.py.bak",
            "scripts/flight/check_pilares_views_freshXpy",
        )
    )


@pytest.mark.parametrize("historical_kind", ["old", "equal"], ids=["old", "equal"])
def test_231z_z09_native_hook_blocks_old_and_allows_equal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, historical_kind: str
) -> None:
    """z-09 DoD: Before linked worktree; During relative native hook; After commit policy holds."""
    real, old, equal, _ = _231z_sources()
    historical = old if historical_kind == "old" else equal
    root, env, _, _, _, _ = _puente_toy(tmp_path, [historical], monkeypatch)
    before = _231z_git(root, env, "rev-parse", "HEAD").stdout.decode().strip()
    linked = tmp_path / "linked"
    _231z_git(root, env, "worktree", "add", "--detach", str(linked), "HEAD")
    assert (linked / ".git").is_file()
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        '#!/bin/sh\nexec "'
        + str(sys.executable).replace("\\", "/")
        + '" -B scripts/flight/check_pilares_views_fresh.py --check-parent\n',
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)
    (linked / views_fresh._PILARES_CHECKER_PATH).write_bytes(real)
    generate_views_and_indices(project_root=linked)
    _231z_git(linked, env, "add", "-A")
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-m",
            "candidate",
        ],
        cwd=linked,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    if historical_kind == "old":
        assert result.returncode != 0 and "falta el commit puente" in output
        assert (
            _231z_git(linked, env, "rev-parse", "HEAD").stdout.decode().strip()
            == before
        )
    else:
        assert result.returncode == 0
        assert (
            _231z_git(linked, env, "rev-parse", "HEAD").stdout.decode().strip()
            != before
        )
        assert (
            _231z_git(linked, env, "rev-parse", "HEAD^").stdout.decode().strip()
            == before
        )
        assert (
            _231z_git(
                linked, env, "show", f"HEAD:{views_fresh._PILARES_CHECKER_PATH}"
            ).stdout
            == real
        )


@pytest.mark.parametrize("historical", ["old", "equal"], ids=["old", "equal"])
def test_231z_z10_parent_check_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, historical: str
) -> None:
    """z-10 DoD: Before snapshots; During parent check; After status, views and files are unchanged."""
    _, old, equal, _ = _231z_sources()
    empty = _tempdir_vacio(tmp_path, monkeypatch)
    source = old if historical == "old" else equal
    root, env, _, _, _, _ = _puente_toy(tmp_path, [source], monkeypatch)
    before_status = _231z_git(root, env, "status", "--porcelain").stdout
    before_files = {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }
    code, _ = views_fresh.check_parent_views(root)
    after_status = _231z_git(root, env, "status", "--porcelain").stdout
    after_files = {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }
    assert code == (1 if historical == "old" else 0)
    assert before_status == after_status and before_files == after_files
    assert not list(empty.iterdir())
