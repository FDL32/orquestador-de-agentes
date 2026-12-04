from __future__ import annotations

import json
import re
from typing import Any

import bus.memory_loader as ml
import pytest


def _observation(
    number: int,
    *,
    domain: str | None = None,
    include_id: bool = True,
) -> dict[str, Any]:
    observation: dict[str, Any] = {
        "timestamp": f"2026-11-{number % 28 + 1:02d}T00:00:00Z",
        "topic": f"footer-{number}",
        "signal": f"footer test lesson {number}",
        "source": "test",
    }
    if domain is not None:
        observation["domain"] = domain
    if include_id:
        observation["id"] = f"footer-{number}"
    return observation


def _automatic_observation(number: int, *, domain: str = "testing") -> dict[str, Any]:
    observation = _observation(number, domain=domain)
    observation.update(
        {
            "id": f"auto-{number}",
            "topic": "architecture",
            "source": "session_close",
            "source_ticket": f"WOT-2026-{number:03d}a",
        }
    )
    return observation


def _family_counts(text: str, prefix: str) -> dict[str, int]:
    line = next(line for line in text.splitlines() if line.startswith(prefix))
    return {
        family: int(count) for family, count in re.findall(r"([a-z-]+)=(\d+)", line)
    }


def _omitted_total(text: str) -> int:
    line = next(
        line for line in text.splitlines() if line.startswith("Esto es un INDICE")
    )
    match = re.search(r"Omitidas: (\d+) con id, (\d+) sin id", line)
    assert match is not None
    return int(match.group(1)) + int(match.group(2))


def _archive_omitted_total(text: str) -> int:
    line = next(
        (
            line
            for line in text.splitlines()
            if "leccion(es) mas no mostrada(s)" in line
        ),
        None,
    )
    if line is None:
        return 0
    return int(re.search(r"^\[(\d+) ", line).group(1))


def _archive_projection(text: str) -> str:
    """Return the shown archive projection without either footer variant."""
    return text.split("\nFamilias no mostradas:", 1)[0].split("\n[", 1)[0].rstrip()


def _index_total(text: str) -> int:
    line = next(
        line for line in text.splitlines() if line.startswith("Indice de memoria")
    )
    return int(re.search(r"\. (\d+) leccion", line).group(1))


def _assert_inclusive_index_partition(
    rendered: str, universe: list[dict[str, Any]]
) -> None:
    omitted = _omitted_total(rendered)
    counts = _family_counts(rendered, "Familias omitidas:")
    assert _index_total(rendered) == len(universe)
    shown = sum(line.startswith("- ") for line in rendered.splitlines())
    assert omitted == len(universe) - shown
    assert sum(counts.values()) == omitted
    assert sum(len(entries) for entries in ml.family_buckets(universe).values()) == len(
        universe
    )


@pytest.mark.parametrize("live_auto", [False, True])
def test_inclusive_index_counts_archive_and_live_automatic_records(
    monkeypatch, live_auto: bool
) -> None:
    archive = [_observation(1, domain="testing"), _automatic_observation(2)]
    live = [_automatic_observation(3)] if live_auto else []
    monkeypatch.setattr(ml, "_read_portable_archive", lambda: list(archive))
    monkeypatch.setattr(ml, "_read_observations", lambda limit=0: list(live))
    monkeypatch.setattr(ml, "_try_read_file", lambda _path: "")
    monkeypatch.setattr(ml, "_get_repo_root", lambda: None)
    monkeypatch.setattr(ml, "_resolve_motor_root", lambda: None)

    universe = ml.vigent_universe()
    rendered = ml.format_memory_index(universe, budget=1_500)

    assert len(universe) == 2 + int(live_auto)
    _assert_inclusive_index_partition(rendered, universe)


def test_inclusive_index_counts_automatic_record_in_paired_motor_destination(
    monkeypatch, tmp_path
) -> None:
    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    motor_archive = motor / ".agent" / "runtime" / "memory" / "archive"
    destino_archive = destino / ".agent" / "runtime" / "memory" / "archive"
    motor_archive.mkdir(parents=True)
    destino_archive.mkdir(parents=True)

    motor_entry = _observation(10, domain="testing")
    destino_auto = _automatic_observation(11)
    (motor_archive / "observations.2026-11.jsonl").write_text(
        json.dumps(motor_entry) + "\n", encoding="utf-8"
    )
    (destino_archive / "observations.2026-11.jsonl").write_text(
        json.dumps(destino_auto) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(ml, "_get_repo_root", lambda: destino)
    monkeypatch.setattr(ml, "_resolve_motor_root", lambda: motor)
    monkeypatch.setattr(ml, "_read_observations", lambda limit=0: [])
    monkeypatch.setattr(ml, "_try_read_file", lambda _path: "")

    universe = ml.vigent_universe()
    rendered = ml.get_session_index(budget=1_500)

    assert len(universe) == 2
    _assert_inclusive_index_partition(rendered, universe)


def test_memory_index_footer_partitions_omitted_entries_by_family() -> None:
    observations = [
        _observation(i, domain=domain, include_id=i % 3 != 0)
        for i, domain in enumerate(
            ["testing", "review-quality", "unknown-domain", None] * 20
        )
    ]

    rendered = ml.format_memory_index(observations, budget=1_500)

    omitted = _omitted_total(rendered)
    counts = _family_counts(rendered, "Familias omitidas:")
    assert omitted > 0
    assert sum(counts.values()) == omitted
    assert counts["testing"] + counts["review-quality"] > 0
    assert counts[ml.FAMILY_NO_DOMAIN] > 0


def test_memory_index_full_footer_has_no_omitted_families() -> None:
    observations = [
        _observation(1, domain="testing"),
        _observation(2, domain="unknown-domain"),
        _observation(3, include_id=False),
    ]

    rendered = ml.format_memory_index(observations, budget=None)

    assert _omitted_total(rendered) == 0
    counts = _family_counts(rendered, "Familias omitidas:")
    assert sum(counts.values()) == 0


def test_bootstrap_archive_footer_partitions_cap_omissions(monkeypatch) -> None:
    observations = [_observation(i, domain="testing") for i in range(70)]
    monkeypatch.setattr(ml, "_read_portable_archive", lambda: observations)
    monkeypatch.setattr(ml, "_try_read_file", lambda _path: "")
    monkeypatch.setattr(ml, "_read_observations", lambda: [])

    rendered = ml.get_bootstrap_context()

    assert ml._BOOTSTRAP_INDEX_CAP == 60
    assert _archive_omitted_total(rendered) == 10
    counts = _family_counts(rendered, "Familias no mostradas:")
    assert sum(counts.values()) == 10
    assert counts["testing"] == 10


def test_domain_archive_footer_has_zero_omitted_families(monkeypatch) -> None:
    observations = [_observation(i, domain="testing") for i in range(4)]
    monkeypatch.setattr(ml, "_read_portable_archive", lambda: observations)
    monkeypatch.setattr(ml, "_try_read_file", lambda _path: "")
    monkeypatch.setattr(ml, "_read_observations", lambda: [])

    rendered = ml.get_review_context("testing")

    counts = _family_counts(rendered, "Familias no mostradas:")
    assert _archive_omitted_total(rendered) == 0
    assert sum(counts.values()) == 0


def test_compact_archive_passes_full_corpus_to_formatter_and_partitions_k(
    monkeypatch,
) -> None:
    observations = [
        _observation(i, domain="testing" if i % 2 else "review-quality")
        for i in range(706)
    ]
    monkeypatch.setattr(ml, "_read_portable_archive", lambda: observations)
    monkeypatch.setattr(ml, "_try_read_file", lambda _path: "")
    monkeypatch.setattr(ml, "_read_observations", lambda: [])

    rendered = ml.get_compact_context()
    legacy_shown = ml._cap_preserving_origins(observations, ml._COMPACT_ARCHIVE_CAP)
    legacy_rendered = ml._format_archive_as_text(
        legacy_shown, total_override=len(observations)
    )

    assert _archive_omitted_total(rendered) == 656
    counts = _family_counts(rendered, "Familias no mostradas:")
    assert sum(counts.values()) == 656
    assert _archive_projection(rendered) == _archive_projection(legacy_rendered)
    rendered_ids = re.findall(r"\((footer-\d+)\)$", rendered, re.MULTILINE)
    assert rendered_ids == [entry["id"] for entry in legacy_shown]


def test_compact_footer_uses_deduplicated_archive_for_k(monkeypatch) -> None:
    observations = [
        _observation(i, domain="testing" if i % 2 else "review-quality")
        for i in range(706)
    ]
    local_observations = observations[:15]
    monkeypatch.setattr(ml, "_read_portable_archive", lambda: observations)
    monkeypatch.setattr(ml, "_try_read_file", lambda _path: "")
    monkeypatch.setattr(ml, "_read_observations", lambda: local_observations)

    rendered = ml.get_compact_context()

    counts = _family_counts(rendered, "Familias no mostradas:")
    assert _archive_omitted_total(rendered) == sum(counts.values())
    assert _archive_omitted_total(rendered) == 641
