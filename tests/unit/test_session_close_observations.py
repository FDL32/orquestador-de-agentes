#!/usr/bin/env python3
"""Tests for session_close_observations.py."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from scripts.session_close_observations import (
    VALID_CATEGORIES,
    is_duplicate,
    is_noise,
    parse_timestamp,
    process_candidates,
    validate_schema,
)


def test_is_noise_tool_called() -> None:
    """Tool X called patterns should be dropped."""
    assert is_noise("Tool view_file called") is True
    assert is_noise("Tool bash called") is True
    assert is_noise("  Tool edit called  ") is True


def test_is_noise_short_entry() -> None:
    """Entries < 30 chars should be dropped."""
    assert is_noise("Short signal") is True
    assert is_noise("x" * 29) is True
    assert is_noise("x" * 30) is False


def test_is_noise_valid_entry() -> None:
    """Valid entries should not be marked as noise."""
    assert is_noise("This is a valid observation signal with enough length") is False
    assert is_noise("WP-2026-132 completed successfully after implementation") is False


def test_validate_schema_missing_field() -> None:
    """Schema validation should fail with missing required field."""
    entry = {
        "timestamp": "2026-05-25T12:00:00Z",
        "signal": "Test signal",
        # Missing: category, source_ticket, topic, source
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is False
    assert any("Campo requerido ausente" in e for e in errors)


def test_validate_schema_invalid_category() -> None:
    """Schema validation should fail with invalid category."""
    entry = {
        "timestamp": "2026-05-25T12:00:00Z",
        "signal": "This is a valid signal with enough length",
        "category": "opinion",  # Invalid
        "source_ticket": "WP-2026-132",
        "topic": "test",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is False
    assert any("Categoria invalida" in e for e in errors)


def test_validate_schema_valid() -> None:
    """Schema validation should pass with valid entry."""
    entry = {
        "timestamp": "2026-05-25T12:00:00Z",
        "signal": "This is a valid observation signal with enough length",
        "category": "fact",
        "source_ticket": "WP-2026-132",
        "topic": "test",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is True
    assert errors == []


def test_validate_schema_short_signal() -> None:
    """Schema validation should fail with signal < 30 chars."""
    entry = {
        "timestamp": "2026-05-25T12:00:00Z",
        "signal": "Short",
        "category": "fact",
        "source_ticket": "WP-2026-132",
        "topic": "test",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is False
    assert any("Signal muy corto" in e for e in errors)


def test_is_duplicate_exact_match() -> None:
    """Exact duplicate within 24h should be detected."""
    now = datetime.now(timezone.utc)
    existing = [
        {
            "timestamp": now.isoformat(),
            "signal": "Test signal",
            "category": "fact",
            "source_ticket": "WP-2026-132",
            "topic": "test",
            "source": "builder",
        }
    ]

    candidate = {
        "timestamp": (now + timedelta(hours=1)).isoformat(),
        "signal": "Test signal",
        "category": "fact",
        "source_ticket": "WP-2026-133",
        "topic": "test",
        "source": "session-close",
    }

    assert is_duplicate(candidate, existing) is True


def test_is_duplicate_different_signal() -> None:
    """Different signal should not be duplicate."""
    now = datetime.now(timezone.utc)
    existing = [
        {
            "timestamp": now.isoformat(),
            "signal": "Test signal A",
            "category": "fact",
            "source_ticket": "WP-2026-132",
            "topic": "test",
            "source": "builder",
        }
    ]

    candidate = {
        "timestamp": (now + timedelta(hours=1)).isoformat(),
        "signal": "Test signal B",
        "category": "fact",
        "source_ticket": "WP-2026-133",
        "topic": "test",
        "source": "session-close",
    }

    assert is_duplicate(candidate, existing) is False


def test_is_duplicate_outside_window() -> None:
    """Duplicate outside 24h window should not be detected."""
    now = datetime.now(timezone.utc)
    existing = [
        {
            "timestamp": now.isoformat(),
            "signal": "Test signal",
            "category": "fact",
            "source_ticket": "WP-2026-132",
            "topic": "test",
            "source": "builder",
        }
    ]

    candidate = {
        "timestamp": (now + timedelta(hours=48)).isoformat(),
        "signal": "Test signal",
        "category": "fact",
        "source_ticket": "WP-2026-133",
        "topic": "test",
        "source": "session-close",
    }

    assert is_duplicate(candidate, existing) is False


# =============================================================================
# Tests WP-2026-177: Domain-based dedup for canonical entries
# =============================================================================


def test_is_duplicate_canonical_exact_match() -> None:
    """Canonical entry duplicate within 24h should be detected by domain match."""
    now = datetime.now(timezone.utc)
    existing = [
        {
            "timestamp": now.isoformat(),
            "signal": "Canonical observation signal",
            "domain": "delivery-hygiene",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-177",
            "topic": "test-canonical",
            "source": "session-close",
        }
    ]

    candidate = {
        "timestamp": (now + timedelta(hours=1)).isoformat(),
        "signal": "Canonical observation signal",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": "code",
        "source_ticket": "WP-2026-177",
        "topic": "test-canonical",
        "source": "session-close",
    }

    assert is_duplicate(candidate, existing) is True


def test_is_duplicate_canonical_different_domain() -> None:
    """Canonical entry with different domain should not be duplicate."""
    now = datetime.now(timezone.utc)
    existing = [
        {
            "timestamp": now.isoformat(),
            "signal": "Canonical observation signal",
            "domain": "delivery-hygiene",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-177",
            "topic": "test-canonical",
            "source": "session-close",
        }
    ]

    candidate = {
        "timestamp": (now + timedelta(hours=1)).isoformat(),
        "signal": "Canonical observation signal",
        "domain": "review-quality",
        "confidence": 0.85,
        "applies_to": "code",
        "source_ticket": "WP-2026-176",
        "topic": "test-canonical",
        "source": "session-close",
    }

    assert is_duplicate(candidate, existing) is False


def test_is_duplicate_canonical_vs_legacy_not_duplicate() -> None:
    """Canonical and legacy entries with same signal+topic are not duplicates."""
    now = datetime.now(timezone.utc)
    existing = [
        {
            "timestamp": now.isoformat(),
            "signal": "Mixed observation signal",
            "category": "fact",
            "source_ticket": "WP-2026-100",
            "topic": "test-mixed",
            "source": "session-close",
        }
    ]

    candidate = {
        "timestamp": (now + timedelta(hours=1)).isoformat(),
        "signal": "Mixed observation signal",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": "code",
        "source_ticket": "WP-2026-177",
        "topic": "test-mixed",
        "source": "session-close",
    }

    assert is_duplicate(candidate, existing) is False


def test_is_duplicate_canonical_outside_window() -> None:
    """Canonical duplicate outside 24h window should not be detected."""
    now = datetime.now(timezone.utc)
    existing = [
        {
            "timestamp": now.isoformat(),
            "signal": "Canonical observation signal",
            "domain": "delivery-hygiene",
            "confidence": 0.9,
            "applies_to": "code",
            "source_ticket": "WP-2026-177",
            "topic": "test-canonical",
            "source": "session-close",
        }
    ]

    candidate = {
        "timestamp": (now + timedelta(hours=48)).isoformat(),
        "signal": "Canonical observation signal",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": "code",
        "source_ticket": "WP-2026-177",
        "topic": "test-canonical",
        "source": "session-close",
    }

    assert is_duplicate(candidate, existing) is False


def test_process_candidates_filters_invalid() -> None:
    """Process should filter out invalid candidates."""
    candidates = [
        {
            "timestamp": "2026-05-25T12:00:00Z",
            "signal": "Short",  # Too short
            "category": "fact",
            "source_ticket": "WP-2026-132",
            "topic": "test",
            "source": "session-close",
        }
    ]
    existing = []

    appended, rejected_reasons = process_candidates(candidates, existing)
    assert len(appended) == 0
    assert len(rejected_reasons) > 0


def test_process_candidates_accepts_valid() -> None:
    """Process should accept valid candidates."""
    candidates = [
        {
            "timestamp": "2026-05-25T12:00:00Z",
            "signal": "This is a valid observation with enough length",
            "category": "fact",
            "source_ticket": "WP-2026-132",
            "topic": "test",
            "source": "session-close",
        }
    ]
    existing = []

    appended, rejected_reasons = process_candidates(candidates, existing)
    assert len(appended) == 1
    assert len(rejected_reasons) == 0


def test_parse_timestamp_with_z() -> None:
    """Parse timestamp with Z suffix."""
    ts = parse_timestamp("2026-05-25T12:00:00Z")
    assert ts.tzinfo is not None


def test_parse_timestamp_with_offset() -> None:
    """Parse timestamp with timezone offset."""
    ts = parse_timestamp("2026-05-25T12:00:00+00:00")
    assert ts.tzinfo is not None


def test_valid_categories() -> None:
    """Test that VALID_CATEGORIES contains expected values."""
    assert {"convention", "decision", "fact", "pattern"} == VALID_CATEGORIES


def test_extract_candidates_from_ticket_unknown_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Extract candidates returns empty list when ticket ID not found in work_plan."""
    fake_plan = tmp_path / "work_plan.md"
    fake_plan.write_text(
        "# Work Plan - WP-2026-001\n## Metadata\n- **ID:** WP-2026-001\n",
        encoding="utf-8",
    )

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "AGENT_DIR", tmp_path)

    candidates = sco.extract_candidates_from_ticket("WP-2026-999")
    assert len(candidates) == 0


# =============================================================================
# Tests para el mapeo deliverable_type -> applies_to (WOT-2026-089f)
# =============================================================================


@pytest.mark.parametrize(
    "deliverable_type,expected_applies_to",
    [
        ("code", "code"),
        ("mixed", "mixed"),
        ("documentation", "docs"),
        ("research", "all"),
        ("analysis", "all"),
    ],
)
def test_extract_candidates_maps_deliverable_type_to_valid_applies_to(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    deliverable_type: str,
    expected_applies_to: str,
) -> None:
    """WOT-2026-089f: the ticket-completion candidate's applies_to must be a
    member of VALID_APPLIES_TO ({code, mixed, docs, all}), never the raw
    deliverable_type value -- they are distinct vocabularies (research/
    analysis do not even exist in VALID_APPLIES_TO)."""
    collab_dir = tmp_path / "collaboration"
    collab_dir.mkdir()
    fake_plan = collab_dir / "work_plan.md"
    fake_plan.write_text(
        "# Work Plan - WOT-2026-089f\n"
        "## Metadata\n"
        "- **ID:** WOT-2026-089f\n"
        f"- **deliverable_type:** {deliverable_type}\n",
        encoding="utf-8",
    )

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "AGENT_DIR", tmp_path)

    candidates = sco.extract_candidates_from_ticket("WOT-2026-089f")
    completion_candidates = [
        c for c in candidates if c.get("topic") == "ticket-completion"
    ]
    assert len(completion_candidates) == 1
    assert completion_candidates[0]["applies_to"] == expected_applies_to


def test_extract_candidates_unknown_deliverable_type_maps_to_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """WOT-2026-089f: when deliverable_type cannot be parsed from work_plan.md
    (regex miss), applies_to must still be a valid enum member -- never the
    literal string 'unknown', which is not in VALID_APPLIES_TO. Mapped to
    'all' deliberately (same conservative choice as research/analysis),
    never the raw fallback value."""
    collab_dir = tmp_path / "collaboration"
    collab_dir.mkdir()
    fake_plan = collab_dir / "work_plan.md"
    fake_plan.write_text(
        "# Work Plan - WOT-2026-089f\n## Metadata\n- **ID:** WOT-2026-089f\n",
        encoding="utf-8",
    )

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "AGENT_DIR", tmp_path)

    candidates = sco.extract_candidates_from_ticket("WOT-2026-089f")
    completion_candidates = [
        c for c in candidates if c.get("topic") == "ticket-completion"
    ]
    assert len(completion_candidates) == 1
    assert completion_candidates[0]["applies_to"] == "all"


def test_extract_candidates_completion_applies_to_always_in_valid_enum(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """WOT-2026-089f, control de no-regresion: para CUALQUIER deliverable_type
    presente en el work_plan (incluido uno futuro no contemplado por el
    mapeo), el applies_to generado debe seguir siendo miembro de
    VALID_APPLIES_TO -- barrera contra una futura ampliacion del mapeo que
    reintroduzca un valor crudo sin pasar por validate_applies_to."""
    import scripts.session_close_observations as sco
    from scripts.validate_observations import VALID_APPLIES_TO

    monkeypatch.setattr(sco, "AGENT_DIR", tmp_path)
    collab_dir = tmp_path / "collaboration"
    collab_dir.mkdir()

    for deliverable_type in (
        "code",
        "mixed",
        "documentation",
        "research",
        "analysis",
        "some-future-unmapped-type",
    ):
        fake_plan = collab_dir / "work_plan.md"
        fake_plan.write_text(
            "# Work Plan - WOT-2026-089f\n"
            "## Metadata\n"
            "- **ID:** WOT-2026-089f\n"
            f"- **deliverable_type:** {deliverable_type}\n",
            encoding="utf-8",
        )
        candidates = sco.extract_candidates_from_ticket("WOT-2026-089f")
        completion = [c for c in candidates if c.get("topic") == "ticket-completion"]
        assert len(completion) == 1
        assert completion[0]["applies_to"] in VALID_APPLIES_TO, (
            f"deliverable_type={deliverable_type!r} produjo "
            f"applies_to={completion[0]['applies_to']!r}, fuera del enum valido"
        )


# =============================================================================
# Tests para load_candidates_from_file (WP-2026-136)
# =============================================================================


def test_load_candidates_from_file_valid_json(tmp_path: Path) -> None:
    """load_candidates_from_file returns list of dicts with valid JSON."""
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text(
        '[{"signal": "Test signal 1", "category": "fact"}, '
        '{"signal": "Test signal 2", "category": "decision"}]',
        encoding="utf-8",
    )

    import scripts.session_close_observations as sco

    result = sco.load_candidates_from_file(str(candidates_file))

    assert len(result) == 2
    assert result[0]["signal"] == "Test signal 1"
    assert result[1]["category"] == "decision"


def test_load_candidates_from_file_file_not_found() -> None:
    """load_candidates_from_file raises FileNotFoundError when file absent."""
    import scripts.session_close_observations as sco

    with pytest.raises(FileNotFoundError, match="Candidates file not found"):
        sco.load_candidates_from_file("/nonexistent/path/candidates.json")


def test_load_candidates_from_file_invalid_json(tmp_path: Path) -> None:
    """load_candidates_from_file raises ValueError with corrupt JSON."""
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text('{"invalid": json, broken}', encoding="utf-8")

    import scripts.session_close_observations as sco

    with pytest.raises(ValueError, match="JSON decode error"):
        sco.load_candidates_from_file(str(candidates_file))


def test_load_candidates_from_file_top_level_not_list(tmp_path: Path) -> None:
    """load_candidates_from_file raises ValueError if top-level is not list."""
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text('{"not": "a list"}', encoding="utf-8")

    import scripts.session_close_observations as sco

    with pytest.raises(ValueError, match="Expected list, got"):
        sco.load_candidates_from_file(str(candidates_file))


def test_load_candidates_from_file_skips_non_dict_elements(
    tmp_path: Path, capsys
) -> None:
    """load_candidates_from_file skips non-dict elements with warning."""
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text(
        '[{"signal": "Valid"}, "string element", 123, null, {"signal": "Also valid"}]',
        encoding="utf-8",
    )

    import scripts.session_close_observations as sco

    result = sco.load_candidates_from_file(str(candidates_file))

    assert len(result) == 2
    assert result[0]["signal"] == "Valid"
    assert result[1]["signal"] == "Also valid"

    captured = capsys.readouterr()
    assert "Warning: Skipping element" in captured.out


def test_main_mutually_exclusive_args(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    """argparse enforces mutual exclusion between --ticket and --candidates."""
    import scripts.session_close_observations as sco

    # Both flags should raise SystemExit due to mutually_exclusive_group(required=True)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "session_close_observations.py",
            "--ticket",
            "WP-2026-001",
            "--candidates",
            "file.json",
        ],
    )

    with pytest.raises(SystemExit):
        sco.main()

    # No flags should also raise SystemExit
    monkeypatch.setattr(sys, "argv", ["session_close_observations.py"])

    with pytest.raises(SystemExit):
        sco.main()


def test_main_with_candidates_flag_does_not_call_extract_from_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main() with --candidates does not call extract_candidates_from_ticket."""
    import scripts.session_close_observations as sco

    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text(
        '[{"timestamp": "2026-05-25T12:00:00Z", "signal": "This is a valid signal with enough length", '
        '"category": "fact", "source_ticket": "WP-2026-136", "topic": "test", "source": "test"}]',
        encoding="utf-8",
    )

    # Patch extract_candidates_from_ticket to verify it's NOT called
    called = {"count": 0}
    original_extract = sco.extract_candidates_from_ticket

    def patched_extract(ticket_id: str) -> list:
        called["count"] += 1
        return original_extract(ticket_id)

    monkeypatch.setattr(sco, "extract_candidates_from_ticket", patched_extract)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "session_close_observations.py",
            "--candidates",
            str(candidates_file),
            "--dry-run",
            "--verbose",
        ],
    )

    # Patch MEMORY_DIR to use tmp_path
    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    monkeypatch.setattr(sco, "REPORT_FILE", tmp_path / "report.md")

    exit_code = sco.main()

    assert exit_code == 0
    assert called["count"] == 0  # extract_candidates_from_ticket was NOT called


def test_load_candidates_from_file_invalid_utf8(tmp_path: Path) -> None:
    """load_candidates_from_file raises ValueError for invalid UTF-8 bytes (strict mode)."""
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_bytes(b'[{"signal": "ok"}' + b"\xff\xfe" + b"]")

    import scripts.session_close_observations as sco

    with pytest.raises(ValueError, match="UTF-8 decode error"):
        sco.load_candidates_from_file(str(candidates_file))


def test_main_empty_candidates_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main() with --candidates pointing to an empty list exits 0 (not an error)."""
    import scripts.session_close_observations as sco

    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "session_close_observations.py",
            "--candidates",
            str(candidates_file),
            "--dry-run",
        ],
    )
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    monkeypatch.setattr(sco, "REPORT_FILE", tmp_path / "report.md")

    exit_code = sco.main()

    assert exit_code == 0


def test_append_observations_override_marks_stable_with_memory_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit stability override writes stable status and memory class."""
    import json

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "signal": "Human confirmed this observation as a stable operational rule",
        "category": "fact",
        "source_ticket": "WOT-2026-124l",
        "topic": "stability-status",
        "source": "session-close",
        "stability_override": "human-confirmed",
    }

    sco.append_observations([entry])

    persisted = json.loads(sco.OBS_FILE.read_text(encoding="utf-8"))
    assert persisted["stability_status"] == "stable"
    assert persisted["memory_class"] == "contrato-operativo"
    assert "stability_override" not in persisted


def test_append_observations_explicit_stable_status_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit stable status is preserved without the transient override."""
    import json

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    entry = {
        "timestamp": (datetime.now(timezone.utc) - timedelta(days=31)).isoformat(),
        "signal": "A caller explicitly marks this observation as stable",
        "category": "fact",
        "source_ticket": "WOT-2026-124l",
        "topic": "stability-status-direct",
        "source": "session-close",
        "stability_status": "stable",
    }

    sco.append_observations([entry])

    persisted = json.loads(sco.OBS_FILE.read_text(encoding="utf-8"))
    assert persisted["stability_status"] == "stable"
    assert persisted["memory_class"] == "contrato-operativo"


def test_append_observations_aged_obsolete_memory_class_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Aged non-override entries discard an obsolete memory class."""
    import json

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    entry = {
        "timestamp": (datetime.now(timezone.utc) - timedelta(days=31)).isoformat(),
        "signal": "An inherited operational class must not survive recalculation",
        "category": "fact",
        "source_ticket": "WOT-2026-124l",
        "topic": "stability-status-obsolete-class",
        "source": "session-close",
        "memory_class": "contrato-operativo",
    }

    sco.append_observations([entry])

    persisted = json.loads(sco.OBS_FILE.read_text(encoding="utf-8"))
    assert persisted["stability_status"] == "no-estable"
    assert "memory_class" not in persisted


def _patch_session_close_now(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    """Patch the module clock while retaining datetime parsing behavior."""
    import scripts.session_close_observations as sco

    class FrozenDateTime(datetime):
        """datetime subclass returning the test-controlled current time."""

        @classmethod
        def now(cls, tz: timezone | None = None) -> datetime:
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(sco, "datetime", FrozenDateTime)


@pytest.mark.parametrize(
    ("age", "expected_status"),
    [
        (timedelta(days=30), "no-estable"),
        (timedelta(days=30) - timedelta(seconds=1), "pendiente"),
    ],
)
def test_append_observations_stability_boundary_is_exact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    age: timedelta,
    expected_status: str,
) -> None:
    """The 30-day threshold is inclusive, with a one-second younger boundary."""
    import json

    import scripts.session_close_observations as sco

    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    _patch_session_close_now(monkeypatch, now)
    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    entry = {
        "timestamp": (now - age).isoformat(),
        "signal": "This observation exercises the exact stability threshold",
        "category": "fact",
        "source_ticket": "WOT-2026-124l",
        "topic": "stability-status-boundary",
        "source": "session-close",
    }

    sco.append_observations([entry])

    persisted = json.loads(sco.OBS_FILE.read_text(encoding="utf-8"))
    assert persisted["stability_status"] == expected_status


def test_append_observations_id_is_stable_when_clock_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ID is independent of clock-derived stability fields."""
    import json

    import scripts.session_close_observations as sco

    timestamp = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    raw_entry = {
        "timestamp": timestamp.isoformat(),
        "signal": "The same raw observation keeps its identity over time",
        "category": "fact",
        "source_ticket": "WOT-2026-124l",
        "topic": "stability-status-id",
        "source": "session-close",
    }

    first_now = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    _patch_session_close_now(monkeypatch, first_now)
    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    first_file = tmp_path / "first.jsonl"
    monkeypatch.setattr(sco, "OBS_FILE", first_file)
    sco.append_observations([dict(raw_entry)])
    first = json.loads(first_file.read_text(encoding="utf-8"))

    second_now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    _patch_session_close_now(monkeypatch, second_now)
    second_file = tmp_path / "second.jsonl"
    monkeypatch.setattr(sco, "OBS_FILE", second_file)
    sco.append_observations([dict(raw_entry)])
    second = json.loads(second_file.read_text(encoding="utf-8"))

    assert first["stability_status"] == "pendiente"
    assert second["stability_status"] == "no-estable"
    assert first["id"] == second["id"]


def test_append_observations_today_is_pending_without_memory_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A current observation is pending and has no memory class."""
    import json

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "signal": "A newly observed operational detail is not stable yet",
        "category": "fact",
        "source_ticket": "WOT-2026-124l",
        "topic": "stability-status",
        "source": "session-close",
    }

    sco.append_observations([entry])

    persisted = json.loads(sco.OBS_FILE.read_text(encoding="utf-8"))
    assert persisted["stability_status"] == "pendiente"
    assert "memory_class" not in persisted


def test_append_observations_aged_entry_is_not_stable_without_memory_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observation aged at least thirty days is not stable without override."""
    import json

    import scripts.session_close_observations as sco

    monkeypatch.setattr(sco, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    entry = {
        "timestamp": (
            datetime.now(timezone.utc) - timedelta(days=30, minutes=1)
        ).isoformat(),
        "signal": "An old observation without human confirmation is not stable",
        "category": "fact",
        "source_ticket": "WOT-2026-124l",
        "topic": "stability-status",
        "source": "session-close",
    }

    sco.append_observations([entry])

    persisted = json.loads(sco.OBS_FILE.read_text(encoding="utf-8"))
    assert persisted["stability_status"] == "no-estable"
    assert "memory_class" not in persisted


# =============================================================================
# Tests WOT-2026-042r: Intra-run dedup + protocol line
# =============================================================================


def test_process_candidates_dedupes_intra_run() -> None:
    """Two identical candidates (same source_ticket+signal) -> 1 appended.

    WOT-2026-042r eje (ii): the same candidate produced twice in the same
    session_close_observations run must be deduped (intra-run only).
    """
    base_candidate = {
        "timestamp": "2026-10-14T00:00:00Z",
        "signal": "WOT-2026-042r completed successfully",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": "code",
        "impact": "medium",
        "source_ticket": "WOT-2026-042r",
        "topic": "ticket-completion",
        "source": "session-close",
    }
    candidates = [base_candidate, dict(base_candidate)]  # exact copy
    appended, rejected_reasons = process_candidates(candidates, [])
    assert len(appended) == 1
    assert len(rejected_reasons) == 1
    assert "Duplicado dentro de la misma corrida" in rejected_reasons[0]


def test_main_prints_observations_protocol_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main() prints the OBSERVATIONS protocol line with appended=0.

    WOT-2026-042r eje (i): the protocol line is printed unconditionally
    (even when nothing was appended), so the consumer can distinguish
    PASS (appended>=1) from SKIP (appended==0).
    """
    import io

    import scripts.session_close_observations as sco

    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text("[]", encoding="utf-8")

    stdout_capture = io.StringIO()

    def _fake_print(*args, **kwargs):
        stdout_capture.write(" ".join(str(a) for a in args) + "\n")

    monkeypatch.setattr(sco, "OBS_FILE", tmp_path / "observations.jsonl")
    monkeypatch.setattr(sco, "REPORT_FILE", tmp_path / "report.md")
    monkeypatch.setattr(__import__("builtins"), "print", _fake_print)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "session_close_observations.py",
            "--candidates",
            str(candidates_file),
            "--dry-run",
        ],
    )

    exit_code = sco.main()

    assert exit_code == 0
    captured = stdout_capture.getvalue()
    assert "OBSERVATIONS appended=0" in captured
    assert "candidates=0" in captured
    assert "ticket=-" in captured


def capsysread() -> str:
    """Read stdout captured by the protocol-line print (WOT-2026-042r)."""
    import io
    import sys

    buf = io.StringIO()
    old_stdout = sys.stdout
    try:
        sys.stdout = buf
        # Re-run main to capture its print
        import scripts.session_close_observations as _sco

        _sco.main()
    except SystemExit:
        pass
    finally:
        sys.stdout = old_stdout
    return buf.getvalue()


# =============================================================================
# Tests WP-2026-177: Canonical schema support
# =============================================================================


def test_validate_schema_canonical_valid() -> None:
    """validate_schema accepts valid canonical entry with domain, confidence, applies_to."""
    entry = {
        "timestamp": "2026-05-30T12:00:00Z",
        "signal": "This is a valid canonical observation with enough length",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": "code",
        "impact": "medium",
        "source_ticket": "WP-2026-177",
        "topic": "test-canonical",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is True
    assert errors == []


def test_validate_schema_canonical_invalid_domain() -> None:
    """validate_schema rejects canonical entry with invalid domain."""
    entry = {
        "timestamp": "2026-05-30T12:00:00Z",
        "signal": "This is a valid canonical observation with enough length",
        "domain": "nonexistent",
        "confidence": 0.9,
        "applies_to": "code",
        "source_ticket": "WP-2026-177",
        "topic": "test",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is False
    assert any("Dominio invalido" in e for e in errors)


def test_validate_schema_canonical_missing_domain_fields() -> None:
    """validate_schema rejects canonical entry missing required domain fields."""
    entry = {
        "timestamp": "2026-05-30T12:00:00Z",
        "signal": "This is a valid observation with enough length",
        "domain": "delivery-hygiene",
        # Missing: confidence, applies_to, source_ticket
        "topic": "test",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is False
    assert any("Campo requerido ausente" in e for e in errors)


def test_validate_schema_canonical_invalid_impact() -> None:
    """validate_schema rejects canonical entry with invalid impact."""
    entry = {
        "timestamp": "2026-05-30T12:00:00Z",
        "signal": "This is a valid observation with enough length",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": "code",
        "impact": "critical",
        "source_ticket": "WP-2026-177",
        "topic": "test",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is False
    assert any("Impacto invalido" in e for e in errors)


@pytest.mark.parametrize("applies_to", ["process", "not-an-applies-to-value"])
def test_validate_schema_canonical_rejects_invalid_applies_to(
    applies_to: str,
) -> None:
    """Canonical validation rejects applies_to values outside its enum."""
    entry = {
        "timestamp": "2026-05-30T12:00:00Z",
        "signal": "This is a valid canonical observation with enough length",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": applies_to,
        "impact": "medium",
        "source_ticket": "WOT-2026-038p",
        "topic": "invalid-applies-to",
        "source": "session-close",
    }

    is_valid, errors = validate_schema(entry)

    assert is_valid is False
    assert any("applies_to" in error for error in errors)


@pytest.mark.parametrize("applies_to", ["code", "mixed", "docs", "all"])
def test_validate_schema_canonical_accepts_valid_applies_to(applies_to: str) -> None:
    """Canonical validation accepts every member of the applies_to enum."""
    entry = {
        "timestamp": "2026-05-30T12:00:00Z",
        "signal": "This is a valid canonical observation with enough length",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": applies_to,
        "impact": "medium",
        "source_ticket": "WOT-2026-038p",
        "topic": "valid-applies-to",
        "source": "session-close",
    }

    is_valid, errors = validate_schema(entry)

    assert is_valid is True
    assert errors == []


def test_writer_uses_validator_applies_to_enum_object() -> None:
    """The writer imports the validator's applies_to enum without copying it."""
    import scripts.session_close_observations as sco
    from scripts.validate_observations import VALID_APPLIES_TO

    assert sco._VALID_APPLIES_TO is VALID_APPLIES_TO


def test_extract_candidates_writes_canonical(monkeypatch, tmp_path: Path) -> None:
    """extract_candidates_from_ticket writes canonical format with domain, confidence, applies_to."""
    import scripts.session_close_observations as sco

    collab_dir = tmp_path / "collaboration"
    collab_dir.mkdir(parents=True, exist_ok=True)
    fake_plan = collab_dir / "work_plan.md"
    fake_plan.write_text(
        "# Work Plan - WP-2026-177\n"
        "## Metadata\n"
        "- **ID:** WP-2026-177\n"
        "- **deliverable_type:** code\n"
        "- **Titulo:** Unificar schema memoria + bridge por domain\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(sco, "AGENT_DIR", tmp_path)

    candidates = sco.extract_candidates_from_ticket("WP-2026-177")
    assert len(candidates) >= 1

    ticket_entry = next(
        (c for c in candidates if c.get("topic") == "ticket-completion"), None
    )
    assert ticket_entry is not None
    assert "domain" in ticket_entry
    assert "confidence" in ticket_entry
    assert "applies_to" in ticket_entry
    assert "impact" in ticket_entry
    assert ticket_entry["domain"] == "delivery-hygiene"
    assert ticket_entry["applies_to"] == "code"

    arch_entry = next((c for c in candidates if c.get("topic") == "architecture"), None)
    if arch_entry:
        assert arch_entry["domain"] == "bus-architecture"
        assert "confidence" in arch_entry
        assert arch_entry["applies_to"] == "code"


def test_validate_schema_legacy_still_valid() -> None:
    """validate_schema still accepts legacy entries with category (backward compat)."""
    entry = {
        "timestamp": "2026-05-25T12:00:00Z",
        "signal": "This is a valid legacy observation with enough length",
        "category": "fact",
        "source_ticket": "WP-2026-132",
        "topic": "test",
        "source": "session-close",
    }
    is_valid, errors = validate_schema(entry)
    assert is_valid is True
    assert errors == []


# WOT-2026-127v


def _session_world_127v(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Crear tres raices: motor con par y raiz activa independiente."""
    motor = tmp_path / "motor"
    paired = tmp_path / "par"
    active = tmp_path / "activa"
    (motor / ".agent" / "config").mkdir(parents=True)
    (paired / ".agent").mkdir(parents=True)
    (active / ".agent").mkdir(parents=True)
    (motor / ".agent" / "config" / "motor_workspace.txt").write_text(
        "par\n", encoding="utf-8", newline="\n"
    )
    return motor, paired, active


def _session_candidate_127v(ticket: str, **extra: object) -> dict:
    """Construir un candidato canonico con relaciones opcionales."""
    candidate: dict[str, object] = {
        "timestamp": "2026-10-14T00:00:00Z",
        "signal": f"senal canonica de {ticket} con longitud suficiente",
        "domain": "delivery-hygiene",
        "confidence": 0.9,
        "applies_to": "code",
        "impact": "medium",
        "source_ticket": ticket,
        "topic": "ticket-completion",
        "source": "session-close",
    }
    candidate.update(extra)
    return candidate


def _prepare_session_127v(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Preparar el mundo temporal de session-close."""
    return _session_world_127v(tmp_path)


def _execute_session_127v(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidates: list[dict],
    roots: tuple[Path, Path, Path],
) -> tuple[int, list[str], str, Path, Path, Path]:
    """Ejecutar main y devolver rc, L1, informe y las tres raices."""
    import json

    import scripts.session_close_observations as sco

    motor, paired, active = roots
    candidates_file = tmp_path / "candidates.json"
    candidates_file.write_text(json.dumps(candidates), encoding="utf-8", newline="\n")
    memory = active / ".agent" / "runtime" / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    obs = memory / "observations.jsonl"
    report = memory / "session_close_report.md"
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(sco, "_MOTOR_ROOT_BOOTSTRAP", motor)
    monkeypatch.setattr(sco, "AGENT_DIR", active / ".agent")
    monkeypatch.setattr(sco, "MEMORY_DIR", memory)
    monkeypatch.setattr(sco, "OBS_FILE", obs)
    monkeypatch.setattr(sco, "REPORT_FILE", report)
    monkeypatch.setattr(
        sco.sys,
        "argv",
        ["session_close_observations.py", "--candidates", str(candidates_file)],
    )
    rc = sco.main()
    lines = obs.read_text(encoding="utf-8").splitlines() if obs.exists() else []
    report_text = report.read_text(encoding="utf-8") if report.exists() else ""
    return rc, lines, report_text, motor, paired, active


def _run_session_127v(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidates: list[dict],
) -> tuple[int, list[str], str, Path, Path, Path]:
    """Preparar y ejecutar la ruta comun de session-close."""
    roots = _prepare_session_127v(tmp_path)
    return _execute_session_127v(tmp_path, monkeypatch, candidates, roots)


@pytest.mark.parametrize("relation", ["supersedes", "refutes"])
def test_session_close_missing_relation_127v(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relation: str
) -> None:
    """b1/b2: candidato sin id y objetivo ausente no llega a L1."""
    rc, lines, report, *_roots = _run_session_127v(
        tmp_path,
        monkeypatch,
        [
            _session_candidate_127v(
                "WOT-2026-127v-b1", **{relation: ["obs-127v-missing"]}
            )
        ],
    )
    assert rc == 0
    assert lines == []
    assert "obs-127v-missing" in report


@pytest.mark.parametrize("site", ["active_archive", "active_l1", "paired_archive"])
def test_session_close_known_relation_sites_127v(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """b3/b4/b10: objetivo admitido en archive/L1 activo o archive pareado."""
    target = {"id": "obs-127v-known"}
    candidate = _session_candidate_127v(
        "WOT-2026-127v-known", supersedes=[target["id"]]
    )
    roots = _prepare_session_127v(tmp_path)
    _motor, paired, active = roots
    memory = active / ".agent" / "runtime" / "memory"
    if site == "active_archive":
        _write_session_jsonl_127v(
            memory / "archive" / "observations.2026-01.jsonl", [target]
        )
    elif site == "active_l1":
        _write_session_jsonl_127v(memory / "observations.jsonl", [target])
    else:
        _write_session_jsonl_127v(
            paired
            / ".agent"
            / "runtime"
            / "memory"
            / "archive"
            / "observations.2026-01.jsonl",
            [target],
        )
    rc, lines, _report, *_ = _execute_session_127v(
        tmp_path, monkeypatch, [candidate], roots
    )
    assert rc == 0
    assert len(lines) == (2 if site == "active_l1" else 1)


def _write_session_jsonl_127v(path: Path, entries: list[dict]) -> None:
    """Escribir JSONL de fixtures de session-close."""
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8",
        newline="\n",
    )


def test_session_close_two_candidates_127v_both_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """b5: B sustituye a A y ambos candidatos se escriben."""
    a = _session_candidate_127v("WOT-2026-127v-a", id="obs-127v-a")
    b = _session_candidate_127v(
        "WOT-2026-127v-b", id="obs-127v-b", supersedes=["obs-127v-a"]
    )
    rc, lines, _report, *_ = _run_session_127v(tmp_path, monkeypatch, [a, b])
    assert rc == 0
    assert len(lines) == 2


@pytest.mark.parametrize("order", [("c", "b"), ("b", "c")])
def test_session_close_relation_fixed_point_127v(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]
) -> None:
    """b6: retirar B tambien retira C, en ambos ordenes de entrada."""
    c = _session_candidate_127v(
        "WOT-2026-127v-c", id="obs-127v-c", supersedes=["obs-127v-b"]
    )
    b = _session_candidate_127v(
        "WOT-2026-127v-b", id="obs-127v-b", supersedes=["obs-127v-missing"]
    )
    by_name = {"b": b, "c": c}
    rc, lines, report, *_ = _run_session_127v(
        tmp_path, monkeypatch, [by_name[order[0]], by_name[order[1]]]
    )
    assert rc == 0
    assert lines == []
    assert "obs-127v-missing" in report
    assert "obs-127v-b" in report


@pytest.mark.parametrize("related", [False, True])
def test_session_close_corrupt_archive_127v(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, related: bool
) -> None:
    """b8/b9: archive roto solo bloquea candidatos relacionales."""
    roots = _prepare_session_127v(tmp_path)
    _motor, _paired, active = roots
    memory = active / ".agent" / "runtime" / "memory"
    broken = memory / "archive" / "observations.2026-12.jsonl"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("{ roto\n", encoding="utf-8", newline="\n")
    extra = {"supersedes": ["obs-127v-missing"]} if related else {}
    candidate = _session_candidate_127v("WOT-2026-127v-b9", **extra)
    rc, lines, _report, *_ = _execute_session_127v(
        tmp_path, monkeypatch, [candidate], roots
    )
    assert rc == (1 if related else 0)
    assert len(lines) == (0 if related else 1)
