"""Contract tests for the cold-start destination adoption classification."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import scripts.check_motor_destination_integration as integration
import scripts.mark_destination_adopted as adoption
from scripts.destination_context import build_map, main as destination_context_main


def _write_fixture(
    tmp_path: Path,
    *,
    adopted: object = True,
    link_prefix: str = "EXF",
    project_prefix: str = "EXF",
    motor_root: Path | None = None,
    write_link: bool = True,
) -> tuple[Path, Path]:
    """Create the smallest destination/motor pair used by the classifier."""
    project_root = tmp_path / "destination"
    motor = motor_root or (tmp_path / "motor")
    project_root.mkdir()
    motor.mkdir(exist_ok=True)
    (project_root / "PROJECT.md").write_text(
        f"# Project\nTicket prefix: {project_prefix}\n", encoding="utf-8"
    )
    if write_link:
        link_path = project_root / ".agent" / "config" / "motor_destination_link.json"
        link_path.parent.mkdir(parents=True)
        payload = {
            "motor_root": str(motor),
            "destination_root": str(project_root),
            "ticket_prefix": link_prefix,
        }
        if adopted is not None:
            payload["adopted"] = adopted
        link_path.write_text(json.dumps(payload), encoding="utf-8")
    return project_root, motor


def _classify(
    project_root: Path,
    motor_root: Path,
    *,
    drift_warning: str | None = None,
) -> str:
    """Call the public classifier while keeping the test explicit about drift."""
    return adoption.classify_destination_adoption(
        project_root, motor_root, drift_warning=drift_warning
    )


def test_no_instalado_has_precedence_over_other_evidence(tmp_path: Path) -> None:
    project_root, motor_root = _write_fixture(tmp_path, write_link=False)

    assert _classify(project_root, motor_root, drift_warning="[WARN] drift") == (
        "NO_INSTALADO"
    )


def test_indeterminado_when_motor_root_cannot_be_resolved(tmp_path: Path) -> None:
    missing_motor = tmp_path / "missing-motor"
    project_root, _ = _write_fixture(tmp_path, motor_root=missing_motor)
    missing_motor.rmdir()

    assert _classify(project_root, missing_motor) == "INDETERMINADO"


@pytest.mark.parametrize("adopted", [None, False])
def test_legacy_sin_adoptar_for_missing_or_false_adopted(
    tmp_path: Path, adopted: object
) -> None:
    project_root, motor_root = _write_fixture(tmp_path, adopted=adopted)

    assert _classify(project_root, motor_root) == "LEGACY_SIN_ADOPTAR"


def test_legacy_state_precedes_prefix_promotion_checks(tmp_path: Path) -> None:
    project_root, motor_root = _write_fixture(
        tmp_path, adopted=False, link_prefix="WOT", project_prefix="WOT"
    )

    assert _classify(project_root, motor_root) == "LEGACY_SIN_ADOPTAR"


def test_adoptado_desfasado_when_drift_is_warn(tmp_path: Path) -> None:
    project_root, motor_root = _write_fixture(tmp_path)

    assert _classify(project_root, motor_root, drift_warning="[WARN] drift") == (
        "ADOPTADO_DESFASADO"
    )


def test_adoptado_al_dia_requires_adoption_and_clean_drift(tmp_path: Path) -> None:
    project_root, motor_root = _write_fixture(tmp_path)

    assert _classify(project_root, motor_root) == "ADOPTADO_AL_DIA"


def test_prefix_divergence_is_contradictory_evidence(tmp_path: Path) -> None:
    project_root, motor_root = _write_fixture(
        tmp_path, link_prefix="EXF", project_prefix="ABC"
    )

    assert _classify(project_root, motor_root) == "INDETERMINADO"


@pytest.mark.parametrize("prefix", ["WP", "WT", "AB", "abcd", "EX1", "WOT", "XXX"])
def test_non_canonical_prefix_never_counts_as_adopted_al_dia(
    tmp_path: Path, prefix: str
) -> None:
    project_root, motor_root = _write_fixture(
        tmp_path, link_prefix=prefix, project_prefix=prefix
    )

    assert _classify(project_root, motor_root) == "INDETERMINADO"


def test_unexpected_classifier_error_degrades_to_indeterminado(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, motor_root = _write_fixture(tmp_path)

    def explode(*_args: object, **_kwargs: object) -> object:
        raise OSError("forced read failure")

    monkeypatch.setattr(adoption, "evaluate_adoption", explode)
    assert _classify(project_root, motor_root) == "INDETERMINADO"


def test_malformed_link_is_no_instalado_even_with_adopted_project(
    tmp_path: Path,
) -> None:
    project_root, motor_root = _write_fixture(tmp_path)
    link_path = project_root / ".agent" / "config" / "motor_destination_link.json"
    link_path.write_text("{not-json", encoding="utf-8")

    assert _classify(project_root, motor_root) == "NO_INSTALADO"


def test_map_places_state_before_identity_and_no_heal_keeps_normal_outputs(
    tmp_path: Path,
) -> None:
    project_root, _motor_root = _write_fixture(tmp_path, adopted=False)

    content = build_map(project_root, max_bytes=204800)
    assert content.index("## DESTINO_ESTADO") < content.index("## Identity & Topology")
    assert "LEGACY_SIN_ADOPTAR" in content

    assert (
        destination_context_main(
            [
                "--bootstrap",
                "--no-heal",
                "--session-type",
                "desarrollo",
                "--project-root",
                str(project_root),
            ]
        )
        == 0
    )
    assert (project_root / ".agent/context/destination_map.md").exists()
    assert (project_root / ".agent/runtime/session/session_type.json").exists()


def test_main_bootstrap_writes_no_instalado_map_without_link(tmp_path: Path) -> None:
    project_root, _motor_root = _write_fixture(tmp_path, write_link=False)

    assert (
        destination_context_main(["--bootstrap", "--project-root", str(project_root)])
        == 1
    )
    map_text = (project_root / ".agent/context/destination_map.md").read_text(
        encoding="utf-8"
    )
    assert map_text.index("## DESTINO_ESTADO") < map_text.index(
        "## Identity & Topology"
    )
    assert "NO_INSTALADO" in map_text


def test_main_bootstrap_writes_indeterminado_map_for_unresolvable_motor(
    tmp_path: Path,
) -> None:
    missing_motor = tmp_path / "missing-motor"
    project_root, _motor_root = _write_fixture(tmp_path, motor_root=missing_motor)
    missing_motor.rmdir()

    assert (
        destination_context_main(["--bootstrap", "--project-root", str(project_root)])
        == 0
    )
    map_text = (project_root / ".agent/context/destination_map.md").read_text(
        encoding="utf-8"
    )
    assert map_text.index("## DESTINO_ESTADO") < map_text.index(
        "## Identity & Topology"
    )
    assert "INDETERMINADO" in map_text


def test_integration_gate_passes_through_for_legacy_non_adopted_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, motor_root = _write_fixture(tmp_path, adopted=False)
    monkeypatch.setattr(integration, "compute_motor_drift", lambda _link: None)

    ok, state = integration.check_destination_adoption(project_root, motor_root)

    assert ok is True
    assert state == "LEGACY_SIN_ADOPTAR"


def test_integration_gate_blocks_adopted_true_with_wp_prefix_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, motor_root = _write_fixture(
        tmp_path, adopted=True, link_prefix="WP", project_prefix="WP"
    )
    monkeypatch.setattr(integration, "compute_motor_drift", lambda _link: None)

    ok, state = integration.check_destination_adoption(project_root, motor_root)

    assert ok is False
    assert state == "INDETERMINADO"


def test_integration_blocks_adopted_true_with_wp_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, motor_root = _write_fixture(
        tmp_path, adopted=True, link_prefix="WP", project_prefix="WP"
    )
    monkeypatch.setattr(integration, "compute_motor_drift", lambda _link: None)
    monkeypatch.setattr(
        integration,
        "check_destination_authority",
        lambda _project_root: (True, "[AUTHORITY] ok"),
    )
    monkeypatch.setattr(integration, "publish_ready_main", lambda _argv: 0)

    assert (
        integration.run_integration(project_root, motor_root, audit_publication=False)
        == integration.EXIT_CHECK_FAILED
    )
