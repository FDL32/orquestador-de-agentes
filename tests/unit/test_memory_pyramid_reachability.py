"""Reachability tests for the memory family pyramid (WOT-2026-124j)."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import bus.memory_loader as memory_loader
import pytest
from bus.memory_loader import VALID_DOMAINS, vigent_universe


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "memory_context.py"


def _lesson(
    index: int,
    *,
    domain: str | None,
    timestamp: str,
    with_id: bool = True,
) -> dict:
    entry = {
        "topic": f"pyramid-topic-{index}",
        "signal": (
            f"Reachability lesson {index} contains a complete signal that must "
            "remain expandable after every family pagination change."
        ),
        "source": "test",
        "timestamp": timestamp,
    }
    if domain is not None:
        entry["domain"] = domain
    if with_id:
        entry["id"] = f"obs-pyramid-{index}"
    return entry


@pytest.fixture
def pyramid_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, list[dict]]:
    """Create an isolated L1 corpus with three domains and one no-domain lesson."""
    root = tmp_path / "project"
    memory = root / ".agent" / "runtime" / "memory"
    memory.mkdir(parents=True)
    domains = sorted(VALID_DOMAINS)[:3]
    entries: list[dict] = [
        _lesson(
            index,
            domain=domains[0],
            timestamp=f"2026-11-{(index % 28) + 1:02d}T{index % 24:02d}:00:00Z",
        )
        for index in range(65)
    ]
    entries.extend(
        [
            _lesson(100, domain=domains[1], timestamp="2026-10-01T00:00:00Z"),
            _lesson(101, domain=domains[2], timestamp="2026-10-02T00:00:00Z"),
            _lesson(
                102,
                domain=None,
                timestamp="2026-10-03T00:00:00Z",
                with_id=False,
            ),
        ]
    )
    (memory / "observations.jsonl").write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    monkeypatch.setattr(memory_loader, "get_agent_dir", lambda: root / ".agent")
    return root, entries


def _run_cli(
    root: Path, *args: str, cli: Path = CLI
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_PROJECT_ROOT"] = str(root)
    return subprocess.run(
        [sys.executable, str(cli), *args],
        cwd=ROOT if cli == CLI else cli.parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _family_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith("- ")]


def _listed_ids(output: str) -> set[str]:
    return {
        line.split(":", 1)[0][2:]
        for line in _family_lines(output)
        if line.startswith("- obs-")
    }


def _replace_once(text: str, old: str, new: str) -> str:
    """Before: receive source text and an expected unique anchor.

    During: assert the anchor occurs exactly once and replace that occurrence.
    After: return the mutated source text or raise for an invalid anchor.
    """
    assert text.count(old) == 1, (
        f"expected one anchor occurrence, got {text.count(old)}"
    )
    return text.replace(old, new)


def test_replace_once_rejects_missing_anchor() -> None:
    """Before: provide source text without the requested anchor.

    During: call the exact-once replacement helper.
    After: require an assertion failure for the absent anchor.
    """
    with pytest.raises(AssertionError):
        _replace_once("present", "missing", "replacement")


def test_d01_families_partition_counts_equal_universe(pyramid_fixture) -> None:
    root, entries = pyramid_fixture
    result = _run_cli(root, "--families")
    assert result.returncode == 0, result.stderr
    counts = {
        line.split(":", 1)[0][2:]: int(line.split(":", 1)[1].split()[0])
        for line in result.stdout.splitlines()
        if line.startswith("- ")
        and ":" in line
        and line.split(":", 1)[1].lstrip()[:1].isdigit()
    }
    assert sum(counts.values()) == len(vigent_universe()) == len(entries)
    assert all(domain in counts for domain in sorted(VALID_DOMAINS))
    assert counts["sin-dominio"] == 1


def test_d02_all_family_pages_equal_universe_without_duplicates(
    pyramid_fixture,
) -> None:
    root, entries = pyramid_fixture
    expected = {entry["id"] for entry in entries if entry.get("id")}
    expected.add("pyramid-topic-102")
    found: list[str] = []
    for family in [*sorted(VALID_DOMAINS), "sin-dominio"]:
        page = 1
        while True:
            result = _run_cli(root, "--family", family, "--page", str(page))
            assert result.returncode == 0, result.stderr
            assert (
                len(result.stdout.encode("utf-8")) <= memory_loader.INDEX_BUDGET_CHARS
            )
            found.extend(_listed_ids(result.stdout))
            footer = next(
                line
                for line in result.stdout.splitlines()
                if line.startswith("pagina ")
            )
            current, total = (int(part) for part in footer.split()[1::2])
            if current == total:
                break
            page += 1
    assert len(found) == len(set(found))
    assert set(found) == {item for item in expected if item.startswith("obs-")}
    assert any(
        "pagina 2 de"
        in _run_cli(root, "--family", sorted(VALID_DOMAINS)[0], "--page", "2").stdout
        for _ in [0]
    )


def test_d03_each_family_line_has_a_complete_recall_route(pyramid_fixture) -> None:
    root, entries = pyramid_fixture
    family = sorted(VALID_DOMAINS)[0]
    page = _run_cli(root, "--family", family, "--page", "1")
    assert page.returncode == 0
    id_line = next(
        line for line in _family_lines(page.stdout) if "obs-pyramid-" in line
    )
    obs_id = id_line.split(":", 1)[0][2:]
    expanded = _run_cli(root, "--recall", "--id", obs_id)
    assert expanded.returncode == 0
    expected_signal = next(
        entry["signal"] for entry in entries if entry.get("id") == obs_id
    )
    assert expected_signal in expanded.stdout

    no_id = _run_cli(root, "--family", "sin-dominio", "--page", "1")
    query_line = next(
        line for line in _family_lines(no_id.stdout) if "pyramid-topic-102" in line
    )
    assert "--recall --query pyramid-topic-102" in query_line
    expanded_query = _run_cli(root, "--recall", "--query", "pyramid-topic-102")
    assert expanded_query.returncode == 0
    assert "Reachability lesson 102 contains a complete signal" in expanded_query.stdout


def test_d04_reachability_is_monotone_after_recent_insertions(pyramid_fixture) -> None:
    root, entries = pyramid_fixture
    before = _run_cli(root, "--family", sorted(VALID_DOMAINS)[0], "--page", "1").stdout
    before_ids = _listed_ids(before)
    memory = root / ".agent" / "runtime" / "memory" / "observations.jsonl"
    additions = [
        _lesson(
            200 + i,
            domain=sorted(VALID_DOMAINS)[0],
            timestamp=f"2026-12-01T{i:02d}:00:00Z",
        )
        for i in range(75)
    ]
    memory.write_text(
        "".join(json.dumps(entry) + "\n" for entry in [*entries, *additions]),
        encoding="utf-8",
    )
    after_ids: set[str] = set()
    for page in range(1, 20):
        result = _run_cli(
            root, "--family", sorted(VALID_DOMAINS)[0], "--page", str(page)
        )
        if result.returncode != 0:
            break
        after_ids.update(_listed_ids(result.stdout))
    assert before_ids <= after_ids


def test_d05_cli_edges_are_distinct(pyramid_fixture) -> None:
    root, _ = pyramid_fixture
    invalid = _run_cli(root, "--family", "not-a-domain")
    assert invalid.returncode == 1
    assert invalid.stderr

    out_of_range = _run_cli(root, "--family", sorted(VALID_DOMAINS)[0], "--page", "999")
    assert out_of_range.returncode == 1
    assert out_of_range.stderr

    empty = _run_cli(root, "--family", "security-gates")
    assert empty.returncode == 0
    assert "0 lecciones" in empty.stdout
    assert "dominio invalido" not in empty.stdout.lower()


def _archive_copy(tmp_path: Path) -> Path:
    payload = subprocess.run(
        ["git", "archive", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    target = tmp_path / "mutant"
    target.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
        archive.extractall(target, filter="data")
    return target


def test_d11_mutants_make_reachability_red_and_fresh_copy_restores_green(
    pyramid_fixture, tmp_path
) -> None:
    root, entries = pyramid_fixture
    family = sorted(VALID_DOMAINS)[0]
    baseline = _run_cli(root, "--family", family, "--page", "1")
    assert baseline.returncode == 0

    mutant = _archive_copy(tmp_path)
    for relative in ("bus/memory_loader.py", "scripts/memory_context.py"):
        source = ROOT / relative
        target = mutant / relative
        target.write_bytes(source.read_bytes())
    loader_path = mutant / "bus" / "memory_loader.py"
    text = loader_path.read_text(encoding="utf-8")
    text = _replace_once(
        text,
        "if current and used + line_bytes > payload_budget:",
        "if False and current and used + line_bytes > payload_budget:",
    )
    loader_path.write_text(text, encoding="utf-8")
    broken = _run_cli(
        root,
        "--family",
        family,
        "--page",
        "2",
        cli=mutant / "scripts" / "memory_context.py",
    )
    assert broken.returncode == 1

    restored = _archive_copy(tmp_path / "restored")
    for relative in ("bus/memory_loader.py", "scripts/memory_context.py"):
        (restored / relative).write_bytes((ROOT / relative).read_bytes())

    def list_family_ids(cli: Path) -> set[str]:
        """Before: receive one CLI copy for the target family.

        During: collect every successful page by its ``pagina X de Y`` footer.
        After: return the complete set of ids listed by the CLI.
        """
        ids: set[str] = set()
        page = 1
        while True:
            result = _run_cli(
                root,
                "--family",
                family,
                "--page",
                str(page),
                cli=cli,
            )
            assert result.returncode == 0, result.stderr
            ids.update(_listed_ids(result.stdout))
            footer = next(
                line
                for line in result.stdout.splitlines()
                if line.startswith("pagina ")
            )
            current, total = (int(part) for part in footer.split()[1::2])
            if current == total:
                break
            page += 1
        return ids

    restored_ids = list_family_ids(restored / "scripts" / "memory_context.py")
    assert "obs-pyramid-0" in restored_ids

    mutant = _archive_copy(tmp_path / "date-cut")
    for relative in ("bus/memory_loader.py", "scripts/memory_context.py"):
        (mutant / relative).write_bytes((ROOT / relative).read_bytes())
    loader_path = mutant / "bus" / "memory_loader.py"
    text = loader_path.read_text(encoding="utf-8")
    text = _replace_once(
        text,
        "        for observation in _dedup_newest([*live, *archived])\n"
        '        if observation.get("status") not in _STALE_STATUSES',
        "        for observation in _dedup_newest([*live, *archived])\n"
        "        if (\n"
        '            observation.get("status") not in _STALE_STATUSES\n'
        '            and str(observation.get("timestamp") or "") >= "2026-11-28"\n'
        "        )",
    )
    loader_path.write_text(text, encoding="utf-8")
    mutant_ids = list_family_ids(mutant / "scripts" / "memory_context.py")
    assert "obs-pyramid-0" not in mutant_ids
    assert "obs-pyramid-27" in mutant_ids
    assert entries


def test_d14a_single_definition_and_three_importers() -> None:
    tree = ast.parse((ROOT / "bus" / "memory_loader.py").read_text(encoding="utf-8"))
    definitions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "vigent_universe"
    ]
    assert len(definitions) == 1
    context = (ROOT / "scripts" / "memory_context.py").read_text(encoding="utf-8")
    health = (ROOT / "scripts" / "check_memory_health.py").read_text(encoding="utf-8")
    test = Path(__file__).read_text(encoding="utf-8")
    assert "vigent_universe" in context
    assert "vigent_universe" in health
    assert "vigent_universe" in test


def test_d14b_stale_after_marker_occurs_once_in_docstring() -> None:
    text = (ROOT / "bus" / "memory_loader.py").read_text(encoding="utf-8")
    assert text.count("STALE-AFTER: WOT-2026-127h, WOT-2026-168a") == 1


def test_d10_docs_name_both_family_commands_without_always_loaded_growth() -> None:
    for relative in (
        "prompts/_shared/memory_bootstrap.md",
        ".agent/rules/common/memory_hierarchy.md",
    ):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert "--families" in text
        assert "--family" in text
    # AGENTS.md se fija por su blob, no por un commit. Si lo cambias a proposito:
    # `git add AGENTS.md` y pon aqui lo que da `git rev-parse :AGENTS.md`.
    assert (ROOT / "AGENTS.md").read_bytes() == subprocess.run(
        ["git", "show", "497be0817cc474d44a081fab18201b4eb08d4bb1"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
