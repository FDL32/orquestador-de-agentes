"""WOT-2026-219g: un solo vocabulario, y los destinos ya instalados lo encuentran.

- Cada palabra del vuelo remite a una fuente que existe y a pilares que siguen vigentes.
- El instalador cambia el glosario viejo de un destino solo si nadie lo ha tocado.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

import pytest
import scripts.install_agent_system as ias


REPO_ROOT = Path(__file__).resolve().parents[2]
RULES = REPO_ROOT / ".agent" / "rules" / "common"
VOCABULARY = RULES / "vocabulario_canonico.md"
POINTER = REPO_ROOT / "agent_system" / "templates" / "glossary.md"
VOCABULARY_PATH = ".agent/rules/common/vocabulario_canonico.md"
RETIRED = REPO_ROOT / "tests" / "fixtures" / "glossary_retirado_219g.md"


def _rows() -> list[list[str]]:
    """Filas (palabra, que es, fuente) de la seccion del vuelo."""
    text = VOCABULARY.read_text(encoding="utf-8")
    section = text.split("### Palabras del vuelo", 1)[1].split("\n### ", 1)[0]
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in section.splitlines()
        if line.startswith("| ")
    ]
    return [row for row in rows if row[0] != "Palabra"]


def _destination(tmp_path: Path, content: bytes | None) -> Path:
    agent = tmp_path / "destino" / ".agent"
    agent.mkdir(parents=True)
    if content is not None:
        (agent / "glossary.md").write_bytes(content)
    return agent


def test_219g_every_word_points_to_a_live_source() -> None:
    pillars = (RULES / "vuelo_pilares.md").read_text(encoding="utf-8")
    state = {
        cells[1].strip(): cells[3].strip()
        for cells in (ln.split("|") for ln in pillars.splitlines())
        if len(cells) > 4 and re.fullmatch(r"P\d+", cells[1].strip())
    }
    rows = _rows()
    words = {word.strip() for row in rows for word in row[0].split(",")}
    assert {"CO", "IM", "TR", "VP", "lente", "relevo", "latido", "corte"} <= words
    for row in rows:
        assert len(row) == 3 and all(row), row
        sources = re.findall(r"`([^`]+)`", row[2])
        cited = re.findall(r"\bP\d+\b", row[2])
        assert sources or cited or "arriba" in row[2], row
        assert [s for s in sources if not (REPO_ROOT / s).is_file()] == [], row
        assert [p for p in cited if state.get(p) != "RATIFICADA"] == [], row


def test_219g_no_word_is_defined_twice() -> None:
    words = [word.strip() for row in _rows() for word in row[0].split(",")]
    assert sorted(words) == sorted(set(words))


def test_219g_the_old_glossaries_only_point() -> None:
    terms = (REPO_ROOT / "docs" / "TERMS.md").read_text(encoding="utf-8")
    pointer = POINTER.read_text(encoding="utf-8")
    assert VOCABULARY_PATH in terms and VOCABULARY_PATH in pointer
    assert "motor_destination_link.json" in pointer and "motor_root" in pointer
    assert "| `repo_motor`" not in terms and "**EventBus**" not in pointer
    # El destino recibe la tabla vacia: la llena su dueno.
    assert pointer.rstrip().splitlines()[-1].startswith("|---")


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_219g_an_untouched_old_glossary_is_replaced(
    tmp_path: Path, newline: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    old = RETIRED.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", newline)
    agent = _destination(tmp_path, old)

    ias.copy_knowledge_docs(REPO_ROOT, agent, dry_run=True)
    assert (agent / "glossary.md").read_bytes() == old
    assert "Would replace" in capsys.readouterr().out

    ias.copy_knowledge_docs(REPO_ROOT, agent)
    assert (agent / "glossary.md").read_bytes() == POINTER.read_bytes()

    capsys.readouterr()
    ias.copy_knowledge_docs(REPO_ROOT, agent)
    assert "glossary.md" not in capsys.readouterr().out


def test_219g_a_glossary_with_owner_changes_is_kept_and_said(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own = RETIRED.read_bytes() + b"- **traductor**: oficio de este proyecto.\n"
    agent = _destination(tmp_path, own)
    ias.copy_knowledge_docs(REPO_ROOT, agent)
    assert (agent / "glossary.md").read_bytes() == own
    out = capsys.readouterr().out
    assert "[WARN]" in out and VOCABULARY_PATH in out


def test_219g_a_glossary_that_already_points_is_left_in_silence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own = POINTER.read_bytes() + b"| TR | traductor | si |\n"
    agent = _destination(tmp_path, own)
    ias.copy_knowledge_docs(REPO_ROOT, agent)
    assert (agent / "glossary.md").read_bytes() == own
    assert "glossary.md" not in capsys.readouterr().out


def test_219g_an_unreadable_glossary_is_kept_and_does_not_stop_the_sync(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = _destination(tmp_path, b"\xff\xfe\x00glosario")
    ias.copy_knowledge_docs(REPO_ROOT, agent)
    assert (agent / "glossary.md").read_bytes() == b"\xff\xfe\x00glosario"
    assert "[WARN]" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["link", "directory"])
def test_219g_a_link_or_a_directory_is_the_owners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent = _destination(tmp_path, RETIRED.read_bytes() if kind == "link" else None)
    if kind == "link":
        # Un enlace de fichero pide permisos en Windows: se finge la respuesta.
        monkeypatch.setattr(ias, "is_link_like", lambda path: True)
    else:
        (agent / "glossary.md").mkdir()
    assert ias.glossary_needs_write(REPO_ROOT, agent) is False
    ias.copy_knowledge_docs(REPO_ROOT, agent)
    assert "[WARN]" in capsys.readouterr().out
    if kind == "link":
        assert (agent / "glossary.md").read_bytes() == RETIRED.read_bytes()
    else:
        assert (agent / "glossary.md").is_dir()
        assert list((agent / "glossary.md").iterdir()) == []


@pytest.mark.parametrize(
    ("content", "listed"),
    [("absent", True), ("retired", True), ("own", False), ("pointer", False)],
)
def test_219g_the_plan_lists_the_glossary_only_when_it_writes_it(
    tmp_path: Path, content: str, listed: bool
) -> None:
    source = {
        "absent": None,
        "retired": RETIRED.read_bytes(),
        "own": b"# mio\n",
        "pointer": POINTER.read_bytes(),
    }[content]
    agent = _destination(tmp_path, source)
    before = source
    targets = ias._collect_write_targets(
        REPO_ROOT / ".agent", agent, ias.SyncPlan(), None
    )
    assert (Path(".agent/glossary.md") in [path for path, _ in targets]) is listed
    ias.copy_knowledge_docs(REPO_ROOT, agent)
    assert ((agent / "glossary.md").read_bytes() != before) is listed


def test_219g_the_fixture_is_the_glossary_that_was_shipped() -> None:
    """El fichero que reconoce el instalador es el que se repartio, no uno parecido."""
    assert (
        hashlib.sha256(RETIRED.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        in ias.RETIRED_GLOSSARY_SHA256
    )
    shown = subprocess.run(
        ["git", "show", "9ef1dec4c:agent_system/templates/glossary.md"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    if shown.returncode != 0:
        pytest.skip("clon sin la historia del glosario")
    assert shown.stdout.replace(b"\r\n", b"\n") == RETIRED.read_bytes().replace(
        b"\r\n", b"\n"
    )
