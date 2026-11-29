"""Tests for the read-only worker-stall probe.

Before: the test helpers create isolated flight registries and SQLite projection
stores with the minimum schema required by the probe.
During: subprocesses execute the real CLI and assert its JSON, exit codes, and
read-only behavior against positive and negative vectors.
After: the complete contract is covered without modifying the repository's
flight detector or any production state.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE = REPO_ROOT / "scripts" / "flight" / "worker_parado_probe.py"
REGISTRY_NAME = "session_registry.json"


def _write_registry(flight_dir: Path, sessions: list[dict]) -> Path:
    """Write one valid registry fixture.

    Before: ``flight_dir`` is a temporary directory and ``sessions`` is a list
    of registry mappings.
    During: serializes the exact ``{"sessions": [...]}`` registry shape.
    After: returns the path written for later hashing and assertions.
    """
    flight_dir.mkdir(parents=True, exist_ok=True)
    path = flight_dir / REGISTRY_NAME
    path.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
    return path


def _create_store(
    path: Path,
    runs: list[dict],
    items: list[dict],
    *,
    missing_table: str | None = None,
    missing_column: tuple[str, str] | None = None,
) -> None:
    """Create the hermetic projection database used by the CLI subprocess.

    Before: ``path`` is a temporary SQLite path and rows contain only the
    fields consumed by the probe.
    During: creates both projection tables unless a requested schema defect is
    being constructed, then inserts the supplied rows.
    After: leaves a closed, readable SQLite database at ``path``.
    """
    connection = sqlite3.connect(path)
    try:
        run_columns = [
            "run_id TEXT",
            "thread_id TEXT",
            "ordinal TEXT",
            "status TEXT",
            "provider_instance_id TEXT",
            "payload_json TEXT",
            "completed_at TEXT",
        ]
        item_columns = [
            "turn_item_id TEXT",
            "thread_id TEXT",
            "run_id TEXT",
            "ordinal TEXT",
            "type TEXT",
            "payload_json TEXT",
        ]
        definitions = {
            "orchestration_v2_projection_runs": run_columns,
            "orchestration_v2_projection_turn_items": item_columns,
        }
        if missing_column is not None:
            table, column = missing_column
            definitions[table] = [
                definition
                for definition in definitions[table]
                if not definition.startswith(f"{column} ")
            ]
        for table, columns in definitions.items():
            if table != missing_table:
                connection.execute(f'CREATE TABLE "{table}" ({", ".join(columns)})')
        if missing_table != "orchestration_v2_projection_runs":
            run_columns_present = [
                definition.split()[0]
                for definition in definitions["orchestration_v2_projection_runs"]
            ]
            if all(column in run_columns_present for column in ("run_id", "thread_id")):
                placeholders = ", ".join("?" for _ in run_columns_present)
                for row in runs:
                    values = [row.get(column) for column in run_columns_present]
                    connection.execute(
                        f'INSERT INTO "orchestration_v2_projection_runs" '  # noqa: S608
                        f"({', '.join(run_columns_present)}) VALUES ({placeholders})",
                        values,
                    )
        if missing_table != "orchestration_v2_projection_turn_items":
            item_columns_present = [
                definition.split()[0]
                for definition in definitions["orchestration_v2_projection_turn_items"]
            ]
            if all(
                column in item_columns_present for column in ("turn_item_id", "run_id")
            ):
                placeholders = ", ".join("?" for _ in item_columns_present)
                for row in items:
                    values = [row.get(column) for column in item_columns_present]
                    connection.execute(
                        f'INSERT INTO "orchestration_v2_projection_turn_items" '  # noqa: S608
                        f"({', '.join(item_columns_present)}) VALUES ({placeholders})",
                        values,
                    )
        connection.commit()
    finally:
        connection.close()


def _run_row(
    run_id: str,
    thread_id: str,
    *,
    ordinal: int = 1,
    status: str = "failed",
    provider: str = "claudeAgent_alvarovans",
    completed_at: str | None = "2026-11-29T10:00:00Z",
) -> dict:
    """Build one projection run row.

    Before: receives the identifiers and status that define a test scenario.
    During: fills unused projection fields with inert values.
    After: returns a mapping accepted by ``_create_store``.
    """
    return {
        "run_id": run_id,
        "thread_id": thread_id,
        "ordinal": ordinal,
        "status": status,
        "provider_instance_id": provider,
        "payload_json": "{}",
        "completed_at": completed_at,
    }


def _item_row(
    item_id: str,
    thread_id: str,
    run_id: str,
    item_type: str,
    payload: object,
    *,
    ordinal: int = 1,
) -> dict:
    """Build one projection turn-item row with JSON serialization.

    Before: receives a payload object or a raw malformed JSON string.
    During: serializes valid payloads while preserving malformed strings for
    fail-closed tests.
    After: returns a mapping accepted by ``_create_store``.
    """
    payload_json = payload if isinstance(payload, str) else json.dumps(payload)
    return {
        "turn_item_id": item_id,
        "thread_id": thread_id,
        "run_id": run_id,
        "ordinal": ordinal,
        "type": item_type,
        "payload_json": payload_json,
    }


def _usage_item(
    item_id: str,
    thread_id: str,
    run_id: str,
    message: str,
    *,
    ordinal: int = 1,
) -> dict:
    """Build a usage-limit error item.

    Before: receives the failure message and projection identifiers.
    During: creates the exact nested failure class required by the contract.
    After: returns an error item fixture.
    """
    return _item_row(
        item_id,
        thread_id,
        run_id,
        "error",
        {"failure": {"class": "usage_limit", "message": message}},
        ordinal=ordinal,
    )


def _notice_item(
    item_id: str,
    thread_id: str,
    run_id: str,
    message: str,
    *,
    ordinal: int = 1,
) -> dict:
    """Build a system-notice item fixture.

    Before: receives the notice text and projection identifiers.
    During: places the text in the required ``message`` field.
    After: returns a system-notice item mapping.
    """
    return _item_row(
        item_id,
        thread_id,
        run_id,
        "system_notice",
        {"message": message},
        ordinal=ordinal,
    )


def _sample_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """Create two positive workers and every required negative control.

    Before: ``tmp_path`` is an empty pytest temporary directory.
    During: creates registry sessions and projection rows covering role,
    status, provider, latest-run, failure-class, and missing-error controls.
    After: returns ``(flight_dir, store_path)`` ready for the real CLI.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    sessions = [
        {
            "code": "im-alvaro",
            "threadId": "t-im-1",
            "role": "implantacion",
            "status": "ACTIVA",
        },
        {
            "code": "tr-brabander",
            "threadId": "t-tr-1",
            "role": "triaje",
            "status": "activa en cola",
        },
        {
            "code": "other-class",
            "threadId": "t-im-2",
            "role": "implantacion",
            "status": "ACTIVA",
        },
        {
            "code": "no-error",
            "threadId": "t-im-3",
            "role": "implantacion",
            "status": "ACTIVA",
        },
        {
            "code": "revived",
            "threadId": "t-im-4",
            "role": "implantacion",
            "status": "ACTIVA",
        },
        {
            "code": "codex",
            "threadId": "t-im-5",
            "role": "implantacion",
            "status": "ACTIVA",
        },
        {
            "code": "opencode",
            "threadId": "t-im-6",
            "role": "implantacion",
            "status": "ACTIVA",
        },
        {
            "code": "orquestadora",
            "threadId": "t-im-7",
            "role": "orquestadora",
            "status": "ACTIVA",
        },
        {
            "code": "supervisora",
            "threadId": "t-im-8",
            "role": "supervisora",
            "status": "ACTIVA",
        },
        {
            "code": "asentada",
            "threadId": "t-im-9",
            "role": "implantacion",
            "status": "ASENTADA",
        },
    ]
    _write_registry(flight_dir, sessions)
    runs = [
        _run_row("r-im-1", "t-im-1", ordinal=2),
        _run_row(
            "r-tr-1",
            "t-tr-1",
            status="interrupted",
            provider="claudeAgent",
            completed_at=None,
        ),
        _run_row("r-other", "t-im-2"),
        _run_row("r-no-error", "t-im-3", status="interrupted"),
        _run_row("r-revived-old", "t-im-4", ordinal=1),
        _run_row("r-revived-new", "t-im-4", ordinal=2, status="completed"),
        _run_row("r-codex", "t-im-5", provider="codex_worker"),
        _run_row("r-opencode", "t-im-6", provider="opencode_worker"),
        _run_row("r-orq", "t-im-7"),
        _run_row("r-sup", "t-im-8"),
        _run_row("r-asentada", "t-im-9"),
    ]
    items = [
        _usage_item("i-im-1", "t-im-1", "r-im-1", "alvaro message", ordinal=2),
        _notice_item("n-im-1", "t-im-1", "r-im-1", "5-hour limit reached", ordinal=1),
        _notice_item("n-im-2", "t-im-1", "r-im-1", "7-day limit reached", ordinal=3),
        _usage_item("i-tr-1", "t-tr-1", "r-tr-1", "brabander message"),
        _notice_item("n-tr-1", "t-tr-1", "r-tr-1", "the limit has been reached"),
        _item_row(
            "i-other",
            "t-im-2",
            "r-other",
            "error",
            {"failure": {"class": "timeout", "message": "no"}},
        ),
        _notice_item("n-no-error", "t-im-3", "r-no-error", "5-hour limit"),
        _usage_item("i-revived", "t-im-4", "r-revived-old", "old"),
        _usage_item("i-codex", "t-im-5", "r-codex", "codex"),
        _usage_item("i-opencode", "t-im-6", "r-opencode", "opencode"),
        _usage_item("i-orq", "t-im-7", "r-orq", "orq"),
        _usage_item("i-sup", "t-im-8", "r-sup", "sup"),
        _usage_item("i-asentada", "t-im-9", "r-asentada", "asentada"),
    ]
    _create_store(store_path, runs, items)
    return flight_dir, store_path


def _run_probe(
    flight_dir: Path | None,
    store_path: Path | None,
    *,
    use_environment: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the production CLI from outside the repository.

    Before: optional paths determine whether flags or documented environment
    variables exercise the declaration path.
    During: invokes the absolute script through the current Python executable,
    capturing both streams without a shell.
    After: returns the complete subprocess result for assertions.
    """
    command = [sys.executable, str(PROBE)]
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    if use_environment:
        if flight_dir is not None:
            environment["FLIGHT_DIR"] = str(flight_dir)
        else:
            environment.pop("FLIGHT_DIR", None)
        if store_path is not None:
            environment["T3_STATE_DB"] = str(store_path)
        else:
            environment.pop("T3_STATE_DB", None)
    else:
        if flight_dir is not None:
            command.extend(["--flight-dir", str(flight_dir)])
        if store_path is not None:
            command.extend(["--store", str(store_path)])
    return subprocess.run(
        command, cwd=str(Path.home()), env=environment, capture_output=True, text=True
    )


def _event_name() -> str:
    """Read the production event constant without invoking CLI I/O.

    Before: the production module is importable but has not been executed as a
    script.
    During: imports the sole event-name constant used by both contracts.
    After: returns the canonical event name for the account-cycle assertion.
    """
    from scripts.flight.worker_parado_probe import EVENT_NAME

    return EVENT_NAME


def _hash(path: Path) -> str:
    """Return a byte hash for a read-only side-effect assertion.

    Before: ``path`` identifies an existing registry or SQLite fixture.
    During: reads bytes without opening the file for writing.
    After: returns the SHA-256 digest.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_cli_emits_exact_worker_shape_and_rcs(tmp_path: Path) -> None:
    """Verify positive output shape, counts, and the empty result contract.

    Before: the fixture contains two valid stopped workers and six categories
    of exclusions.
    During: runs the real CLI once with flags and once with an empty registry.
    After: rc 1/0 and every required JSON key are exact.
    """
    flight_dir, store_path = _sample_fixture(tmp_path)
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    output = json.loads(result.stdout)
    assert set(output) == {"evento", "workers", "n", "n_preferida"}
    assert output["evento"] == _event_name()
    assert output["n"] == 2
    assert output["n_preferida"] == 1
    assert {worker["code"] for worker in output["workers"]} == {
        "im-alvaro",
        "tr-brabander",
    }
    assert all(
        set(worker)
        == {
            "code",
            "threadId",
            "providerInstanceId",
            "cuenta",
            "runId",
            "runStatus",
            "ventana",
            "failureMessage",
            "completedAt",
        }
        for worker in output["workers"]
    )
    assert result.stderr == ""

    empty_flight = tmp_path / "empty-flight"
    _write_registry(empty_flight, [])
    empty_result = _run_probe(empty_flight, store_path)
    assert empty_result.returncode == 0
    assert json.loads(empty_result.stdout) == {
        "evento": _event_name(),
        "workers": [],
        "n": 0,
        "n_preferida": 0,
    }


def test_cli_supports_environment_declaration_and_brabander_preference_control(
    tmp_path: Path,
) -> None:
    """Verify environment discovery and the exact preferred-account rule.

    Before: only the literal ``claudeAgent`` provider has a stopped worker.
    During: invokes the CLI with ``FLIGHT_DIR`` and ``T3_STATE_DB`` only.
    After: the worker is emitted as ``brabander`` but is not preferred.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "only-brabander",
                "threadId": "t-br-1",
                "role": "triaje",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-br-1", "t-br-1", provider="claudeAgent", status="interrupted")],
        [_usage_item("i-br-1", "t-br-1", "r-br-1", "brabander only")],
    )
    result = _run_probe(flight_dir, store_path, use_environment=True)
    assert result.returncode == 1
    output = json.loads(result.stdout)
    assert output["n_preferida"] == 0
    assert output["workers"][0]["cuenta"] == "brabander"


@pytest.mark.parametrize(
    ("message", "expected"),
    [("5-hour limit reached", "5h"), ("7-day limit reached", "semanal")],
)
def test_cli_maps_notice_windows_and_latest_notice_wins(
    tmp_path: Path, message: str, expected: str
) -> None:
    """Map recognized windows and select the greatest notice ordinal.

    Before: a candidate run contains several notices, including a recognized
    notice at the greatest ordinal.
    During: the real subprocess parses the run-local items.
    After: ``ventana`` equals the mapping of the greatest matching notice.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "window",
                "threadId": "t-window",
                "role": "implantacion",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-window", "t-window")],
        [
            _usage_item("i-window", "t-window", "r-window", "failure"),
            _notice_item("n-old", "t-window", "r-window", "the limit", ordinal=1),
            _notice_item("n-new", "t-window", "r-window", message, ordinal=2),
        ],
    )
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    assert json.loads(result.stdout)["workers"][0]["ventana"] == expected


def test_cli_maps_missing_or_unrecognized_window_to_null(tmp_path: Path) -> None:
    """Return null when no run-local notice identifies a quota window.

    Before: the candidate has an eligible usage-limit error and an unqualified
    ``the limit`` notice, but no five-hour or seven-day text.
    During: executes the real CLI.
    After: the emitted window is JSON null.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "no-window",
                "threadId": "t-no-window",
                "role": "implantacion",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-no-window", "t-no-window")],
        [_usage_item("i-no-window", "t-no-window", "r-no-window", "failure")],
    )
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    assert json.loads(result.stdout)["workers"][0]["ventana"] is None


def test_multiple_error_items_select_only_latest_usage_limit_message(
    tmp_path: Path,
) -> None:
    """Select the greatest-ordinal usage-limit error and ignore other classes.

    Before: one run has two error items, only one matching the exact failure
    class, plus a second matching item at a later ordinal.
    During: executes the complete item-selection path through the CLI.
    After: only the matching item contributes its message.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "multi-error",
                "threadId": "t-multi",
                "role": "implantacion",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-multi", "t-multi")],
        [
            _item_row(
                "i-timeout",
                "t-multi",
                "r-multi",
                "error",
                {"failure": {"class": "timeout", "message": "ignore"}},
                ordinal=1,
            ),
            _usage_item("i-usage-old", "t-multi", "r-multi", "old usage", ordinal=2),
            _usage_item("i-usage-new", "t-multi", "r-multi", "new usage", ordinal=3),
        ],
    )
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    worker = json.loads(result.stdout)["workers"][0]
    assert worker["failureMessage"] == "new usage"


def test_usage_limit_message_wins_over_later_irrelevant_error(
    tmp_path: Path,
) -> None:
    """Select a usage-limit failure before taking the ordinal maximum.

    Before: one run has a usage-limit error at a lower ordinal and a
    higher-ordinal error from another failure class.
    During: executes the complete item-selection path through the CLI.
    After: the run remains a worker candidate and emits the usage-limit
    message rather than the later irrelevant error message.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "early-usage",
                "threadId": "t-early-usage",
                "role": "implantacion",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-early-usage", "t-early-usage")],
        [
            _usage_item(
                "i-usage-early",
                "t-early-usage",
                "r-early-usage",
                "usage limit early",
                ordinal=1,
            ),
            _item_row(
                "i-timeout-late",
                "t-early-usage",
                "r-early-usage",
                "error",
                {"failure": {"class": "timeout", "message": "timeout late"}},
                ordinal=2,
            ),
        ],
    )
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    worker = json.loads(result.stdout)["workers"][0]
    assert worker["failureMessage"] == "usage limit early"


def test_irrelevant_later_notice_does_not_hide_limit_window(tmp_path: Path) -> None:
    """Ignore unrelated system notices when selecting the quota window.

    Before: a recognized five-hour notice has a lower ordinal than an
    unrelated plugin sign-in notice in the same candidate run.
    During: executes the complete run-local item-selection path through the
    real CLI subprocess.
    After: the recognized notice still supplies ``ventana == "5h"``.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "notice-filter",
                "threadId": "t-notice-filter",
                "role": "implantacion",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-notice-filter", "t-notice-filter")],
        [
            _usage_item(
                "i-notice-filter",
                "t-notice-filter",
                "r-notice-filter",
                "failure",
            ),
            _notice_item(
                "n-limit",
                "t-notice-filter",
                "r-notice-filter",
                "5-hour limit reached",
                ordinal=1,
            ),
            _notice_item(
                "n-unrelated",
                "t-notice-filter",
                "r-notice-filter",
                "plugin sign-in required",
                ordinal=2,
            ),
        ],
    )
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    worker = json.loads(result.stdout)["workers"][0]
    assert worker["ventana"] == "5h"


def test_notices_without_usage_limit_do_not_create_worker(tmp_path: Path) -> None:
    """Keep a run excluded when it has notices but no matching error.

    Before: the run is failed and Claude-backed, but its items are notices and
    a non-usage error.
    During: invokes the real read-only CLI.
    After: the output is the valid empty event with rc 0.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "notice-only",
                "threadId": "t-notice",
                "role": "triaje",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-notice", "t-notice")],
        [
            _notice_item("n-notice", "t-notice", "r-notice", "5-hour limit"),
            _item_row(
                "i-timeout",
                "t-notice",
                "r-notice",
                "error",
                {"failure": {"class": "timeout", "message": "no"}},
            ),
        ],
    )
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 0
    assert json.loads(result.stdout)["workers"] == []


@pytest.mark.parametrize("item_type", ["error", "system_notice"])
def test_candidate_malformed_payload_is_fail_closed(
    tmp_path: Path, item_type: str
) -> None:
    """Reject malformed JSON in either candidate item type.

    Before: a qualifying latest failed Claude run contains one malformed error
    or system-notice payload.
    During: invokes the subprocess and captures stdout/stderr.
    After: rc 2 is named in stderr and no event object reaches stdout.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    _write_registry(
        flight_dir,
        [
            {
                "code": "bad-payload",
                "threadId": "t-bad",
                "role": "implantacion",
                "status": "ACTIVA",
            }
        ],
    )
    _create_store(
        store_path,
        [_run_row("r-bad", "t-bad")],
        [_item_row("i-bad", "t-bad", "r-bad", item_type, "not json")],
    )
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 2
    assert "payload" in result.stderr.casefold()
    assert result.stdout.strip() == ""
    assert "evento" not in result.stdout


@pytest.mark.parametrize(
    ("cause", "expected_cause"),
    [
        ("missing-store", "store-missing"),
        ("corrupt-store", "store-corrupt"),
        ("missing-table", "store-schema-missing-table"),
        ("missing-column", "store-schema-missing-column"),
        ("missing-registry", "registry-missing"),
        ("invalid-registry-json", "registry-truncated"),
        ("invalid-registry-type", "registry-invalid-type"),
    ],
)
def test_infrastructure_causes_return_rc2_without_event(
    tmp_path: Path, cause: str, expected_cause: str
) -> None:
    """Return rc 2 for each named registry, store, and schema failure.

    Before: ``cause`` selects one independent invalid input while preserving
    the other side of the flight/store pair where possible.
    During: runs the actual CLI with flags.
    After: stderr names the failure and stdout contains no event object.
    """
    flight_dir = tmp_path / "flight"
    store_path = tmp_path / "statev2.sqlite"
    sessions = [
        {
            "code": "candidate",
            "threadId": "t-cause",
            "role": "implantacion",
            "status": "ACTIVA",
        }
    ]
    _write_registry(flight_dir, sessions)
    _create_store(
        store_path,
        [_run_row("r-cause", "t-cause")],
        [_usage_item("i-cause", "t-cause", "r-cause", "failure")],
    )
    if cause == "missing-store":
        store_path.unlink()
    elif cause == "corrupt-store":
        store_path.write_bytes(b"not a sqlite database")
    elif cause == "missing-table":
        store_path.unlink()
        _create_store(
            store_path, [], [], missing_table="orchestration_v2_projection_turn_items"
        )
    elif cause == "missing-column":
        store_path.unlink()
        _create_store(
            store_path,
            [],
            [],
            missing_column=("orchestration_v2_projection_runs", "provider_instance_id"),
        )
    elif cause == "missing-registry":
        (flight_dir / REGISTRY_NAME).unlink()
    elif cause == "invalid-registry-json":
        (flight_dir / REGISTRY_NAME).write_text("{", encoding="utf-8")
    elif cause == "invalid-registry-type":
        (flight_dir / REGISTRY_NAME).write_text('{"sessions": "bad"}', encoding="utf-8")

    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 2
    assert result.stdout.strip() == ""
    assert "evento" not in result.stdout
    assert expected_cause in result.stderr


def test_undeclared_flight_returns_rc3_without_event(tmp_path: Path) -> None:
    """Reject a missing flight declaration before opening any store.

    Before: no CLI flag or ``FLIGHT_DIR`` environment variable is supplied.
    During: runs the script from outside the repository.
    After: rc 3 and a named declaration error are returned without stdout.
    """
    result = _run_probe(None, tmp_path / "unused.sqlite", use_environment=True)
    assert result.returncode == 3
    assert "flight-dir" in result.stderr
    assert result.stdout.strip() == ""


def test_registry_and_store_bytes_are_unchanged_and_store_connection_is_read_only(
    tmp_path: Path,
) -> None:
    """Prove the probe does not mutate registry or SQLite bytes.

    Before: a valid candidate registry and store are hashed before execution.
    During: runs the real CLI, then opens the same fixture through the mandated
    read-only helper and attempts a write.
    After: hashes are unchanged and SQLite rejects the write with query_only.
    """
    flight_dir, store_path = _sample_fixture(tmp_path)
    registry_path = flight_dir / REGISTRY_NAME
    before_registry = _hash(registry_path)
    before_store = _hash(store_path)
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    assert _hash(registry_path) == before_registry
    assert _hash(store_path) == before_store

    from scripts.flight.verify_user_authorization import open_store_ro

    connection = open_store_ro(store_path)
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE write_must_fail (value TEXT)")
    finally:
        connection.close()
    source = PROBE.read_text(encoding="utf-8")
    assert "import comms_alert" not in source
    assert "from scripts.flight import comms_alert" not in source


def test_cli_reads_store_in_one_explicit_transaction(tmp_path: Path) -> None:
    """Require one read transaction around every production store query.

    Before: the hermetic fixture contains one valid stopped worker and the
    production probe has no explicit transaction assertion in this test.
    During: executes the real CLI subprocess, then inspects the source ordering
    because a transaction opened inside that subprocess is not observable from
    a separate process without introducing timing-dependent concurrency.
    After: the CLI still emits the worker and the source opens ``BEGIN`` before
    ``_check_schema`` and rolls it back in the connection's ``finally`` block.
    """
    flight_dir, store_path = _sample_fixture(tmp_path)
    result = _run_probe(flight_dir, store_path)
    assert result.returncode == 1
    assert json.loads(result.stdout)["n"] == 2

    source = PROBE.read_text(encoding="utf-8")
    begin_positions = [
        position
        for position in (
            source.find('connection.execute("BEGIN")'),
            source.find('connection.execute("BEGIN DEFERRED")'),
        )
        if position >= 0
    ]
    assert begin_positions, "detect() must explicitly begin its read transaction"
    begin_position = min(begin_positions)
    check_schema_position = source.index("_check_schema(connection)")
    assert begin_position < check_schema_position

    finally_position = source.index("        finally:", check_schema_position)
    rollback_position = source.find('connection.execute("ROLLBACK")', finally_position)
    assert rollback_position >= 0
    assert rollback_position > finally_position


def test_account_cycle_accepts_canonical_event_and_rejects_unknown(
    tmp_path: Path,
) -> None:
    """Cross-check the emitted event against the account-cycle allowlist.

    Before: the probe's canonical event constant is available and account
    cycle has no cache, so the event reaches its documented cache error.
    During: executes the real account-cycle CLI for the canonical and unknown
    event names.
    After: canonical is not argparse rc 2; unknown is rc 2 and named.
    """
    account_cycle = REPO_ROOT / "scripts" / "flight" / "account_cycle.py"
    canonical = subprocess.run(
        [sys.executable, str(account_cycle), "--evento", _event_name()],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert canonical.returncode != 2
    assert "evento desconocido" not in f"{canonical.stdout}\n{canonical.stderr}"

    unknown = subprocess.run(
        [sys.executable, str(account_cycle), "--evento", "evento_que_no_existe"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert unknown.returncode == 2
    assert "evento desconocido" in f"{unknown.stdout}\n{unknown.stderr}"


def test_sibling_detector_remains_untouched(tmp_path: Path) -> None:
    """Verify the sibling detector and its test path have no diff.

    Before: this test file is untracked but the two protected paths are
    unchanged by the implementation task.
    During: asks Git for the exact two-path diff from the current checkout.
    After: the result is empty, proving no sibling edits were introduced.
    """
    result = subprocess.run(
        [
            "git",
            "diff",
            "--name-only",
            "--",
            "scripts/flight/hilo_failed_detector.py",
            "tests/unit/test_hilo_failed_detector.py",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == ""
