"""Pruebas del nucleo puro de retirada derivada de memoria."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from bus import memory_retirement
from bus.memory_retirement import derive_retirements, load_reference_universe


def _entry(
    obs_id: str,
    *,
    signal: str = "senal compartida",
    timestamp: str = "2026-12-01T00:00:00Z",
    **relations: Any,
) -> dict[str, Any]:
    """Construir una entrada minima y valida para el grafo de retirada."""
    return {
        "id": obs_id,
        "signal": signal,
        "timestamp": timestamp,
        **relations,
    }


def test_supersedes_retires_existing_id_and_no_relation_retires_nothing() -> None:
    """Una relacion supersedes solo afecta al id que existe."""
    target = _entry("obs-target")
    derived = _entry("obs-derived", supersedes=["obs-target"])

    result = derive_retirements([target, derived])
    assert result.retired == {"obs-target": "superseded"}

    no_relation = derive_retirements([target, _entry("obs-other")])
    assert no_relation.retired == {}


@pytest.mark.parametrize(
    ("relation", "expected"),
    [
        ({"refutes": ["obs-target"]}, "refuted"),
        ({"supersedes": ["obs-target"], "refutes": ["obs-target"]}, "refuted"),
    ],
)
def test_refutes_has_precedence_over_superseded(
    relation: dict[str, Any], expected: str
) -> None:
    """Refuted gana aunque exista tambien una relacion superseded."""
    result = derive_retirements(
        [_entry("obs-target"), _entry("obs-derived", **relation)]
    )
    assert result.retired["obs-target"] == expected


def test_legacy_superseded_by_plus_refutes_is_refuted() -> None:
    """Las relaciones legacy participan en el mismo calculo de precedencia."""
    target = _entry("obs-target", superseded_by="obs-derived")
    derived = _entry("obs-derived", refutes=["obs-target"])

    result = derive_retirements([target, derived])
    assert result.retired == {"obs-target": "refuted"}


def test_cycle_does_not_auto_retire_and_emits_header_warning() -> None:
    """Un SCC de dos nodos queda bloqueado y se anuncia en la cabecera."""
    first = _entry("obs-a", supersedes=["obs-b"])
    second = _entry("obs-b", refutes=["obs-a"])

    result = derive_retirements([first, second])
    assert result.retired == {}
    assert any(
        "AVISO" in warning and "ciclo" in warning.lower() for warning in result.warnings
    )
    assert "AVISO" in result.header


def test_overloaded_id_is_fail_closed() -> None:
    """Copias de signal incoherente no se retiran y quedan overloaded."""
    first = _entry("obs-target", signal="senal A")
    conflicting = _entry("obs-target", signal="senal B")
    derived = _entry("obs-derived", supersedes=["obs-target"])

    result = derive_retirements([first, conflicting, derived])
    assert result.retired == {}
    assert result.overloaded == {"obs-target"}
    assert any("overloaded" in warning for warning in result.warnings)


def test_dangling_relation_never_retires_target() -> None:
    """Una referencia colgante no puede crear una retirada."""
    result = derive_retirements([_entry("obs-derived", refutes=["obs-missing"])])
    assert result.retired == {}
    assert any("colgante" in warning.lower() for warning in result.warnings)


def test_same_status_uses_newest_timestamp_then_lexicographically_smallest_id() -> None:
    """La seleccion de by_id es determinista dentro del mismo estado."""
    target = _entry("obs-target")
    old = _entry("obs-z", timestamp="2026-12-01T00:00:00Z", supersedes=["obs-target"])
    newer_a = _entry(
        "obs-b", timestamp="2026-12-02T00:00:00Z", supersedes=["obs-target"]
    )
    newer_b = _entry(
        "obs-a", timestamp="2026-12-02T00:00:00Z", supersedes=["obs-target"]
    )

    result = derive_retirements([target, old, newer_a, newer_b])
    assert result.by_id["obs-target"] == "obs-a"


def test_load_reference_universe_unions_archives_and_both_l1_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """El universo combina archives y L1 del motor y su destino pareado."""
    motor = tmp_path / "motor"
    destination = tmp_path / "destination"
    (motor / ".agent" / "runtime" / "memory").mkdir(parents=True)
    (destination / ".agent" / "runtime" / "memory").mkdir(parents=True)
    (motor / ".agent" / "runtime" / "memory" / "observations.jsonl").write_text(
        json.dumps(_entry("obs-motor-l1")) + "\n", encoding="utf-8"
    )
    (destination / ".agent" / "runtime" / "memory" / "observations.jsonl").write_text(
        json.dumps(_entry("obs-destino-l1")) + "\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        memory_retirement, "resolve_paired_destination", lambda _: destination
    )
    monkeypatch.setattr(
        memory_retirement,
        "read_archive_observations",
        lambda root: (
            [_entry("obs-motor-archive")]
            if root == motor
            else [_entry("obs-destino-archive")]
        ),
    )

    universe = load_reference_universe(motor, l1="both")
    assert {entry["id"] for entry in universe} == {
        "obs-motor-l1",
        "obs-destino-l1",
        "obs-motor-archive",
        "obs-destino-archive",
    }
