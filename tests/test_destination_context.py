"""Tests for scripts/destination_context.py.

Covers:
- New destination without graphify produces a useful map
- Absence of git does not crash
- Unversioned repo (no .git) does not crash
- Missing/invalid motor_destination_link.json gives clear error
- Byte budget truncation preserves identity + operational state
- Optional files missing degrades cleanly
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from scripts.destination_context import (
    _bare_root_warning,
    _print_summary,
    _schema_tuple,
    _write_map,
    build_map,
    compute_agents_drift,
    compute_contract_surface_drift,
    compute_motor_drift,
    extract_file_preview,
    get_git_info,
    get_operational_state,
    main,
    resolve_motor_link,
)


def _write_link(project_root: Path, *, ticket_prefix: str | None = None) -> dict:
    """Helper: write a valid motor_destination_link.json in the project."""
    config_dir = project_root / ".agent" / "config"
    config_dir.mkdir(parents=True)
    payload = {
        "motor_root": str(project_root.resolve()),
        "destination_root": str(project_root.resolve()),
        "motor_version": "9.15.0-test",
        "destination_id": project_root.name,
        "ticket_prefix": ticket_prefix,
        "created_at": "2026-06-05T00:00:00+00:00",
        "manifest_version": "1.0",
    }
    link_path = config_dir / "motor_destination_link.json"
    link_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _write_work_plan(project_root: Path, *, ticket_id: str = "WT-9999-NNN") -> None:
    """Helper: write a minimal work_plan.md in the project."""
    collab = project_root / ".agent" / "collaboration"
    collab.mkdir(parents=True)
    content = (
        f"# Work Ticket - {ticket_id}\n"
        f"\n"
        f"## Metadata\n"
        f"- **ID:** {ticket_id}\n"
        f"- **Title:** Test ticket for destination context\n"
        f"- **Priority:** Alta\n"
        f"- **Estado:** APPROVED\n"
        f"- **deliverable_type:** code\n"
    )
    (collab / "work_plan.md").write_text(content, encoding="utf-8")


def _write_state_md(project_root: Path) -> None:
    """Helper: write a minimal STATE.md in the project."""
    collab = project_root / ".agent" / "collaboration"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "STATE.md").write_text(
        "ACTIVE_TICKET: WT-9999-NNN\nSTATUS: IN_PROGRESS\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# resolve_motor_link
# ---------------------------------------------------------------------------


def test_resolve_motor_link_valid(tmp_path):
    """Valid link returns parsed dict."""
    payload = _write_link(tmp_path, ticket_prefix="WT")
    result = resolve_motor_link(tmp_path)
    assert result is not None
    assert result["motor_root"] == payload["motor_root"]
    assert result["ticket_prefix"] == "WT"


def test_resolve_motor_link_missing(tmp_path):
    """Missing link returns None."""
    assert resolve_motor_link(tmp_path) is None


def test_resolve_motor_link_invalid_json(tmp_path):
    """Invalid JSON returns None."""
    config_dir = tmp_path / ".agent" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "motor_destination_link.json").write_text(
        "{invalid", encoding="utf-8"
    )
    assert resolve_motor_link(tmp_path) is None


# ---------------------------------------------------------------------------
# get_git_info
# ---------------------------------------------------------------------------


def test_git_info_no_git_dir(tmp_path):
    """No .git directory returns None."""
    info = get_git_info(tmp_path)
    assert info is None


def test_git_info_clean_repo(tmp_path):
    """Clean git repo returns clean status."""
    import subprocess

    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=tmp_path,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=tmp_path, capture_output=True
    )
    (tmp_path / "README.md").write_text("# Test", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, capture_output=True)

    info = get_git_info(tmp_path)
    assert info is not None
    assert info["branch"] in ("main", "master")
    assert info["dirty"] is False
    assert "error" not in info


# ---------------------------------------------------------------------------
# extract_file_preview
# ---------------------------------------------------------------------------


def test_extract_file_preview(tmp_path):
    """Returns first N lines of a text file."""
    f = tmp_path / "test.md"
    f.write_text("line1\nline2\nline3\n", encoding="utf-8")
    preview = extract_file_preview(f, max_lines=2)
    assert preview is not None
    assert "line1" in preview
    assert "line2" in preview
    assert "line3" not in preview


def test_extract_file_preview_missing(tmp_path):
    """Missing file returns None."""
    assert extract_file_preview(tmp_path / "nonexistent.md") is None


# ---------------------------------------------------------------------------
# get_operational_state
# ---------------------------------------------------------------------------


def test_get_operational_state_no_collab(tmp_path):
    """No collaboration directory returns empty state."""
    state = get_operational_state(tmp_path)
    assert state.get("ticket_id") is None
    assert state.get("state_md_present") is False


def test_get_operational_state_with_ticket(tmp_path):
    """Active ticket ID is parsed from work_plan.md."""
    _write_work_plan(tmp_path, ticket_id="WT-9999-NNN")
    state = get_operational_state(tmp_path)
    assert state["ticket_id"] == "WT-9999-NNN"
    assert state["ticket_title"] == "Test ticket for destination context"
    assert state["estado"] == "APPROVED"


def test_get_operational_state_with_state_md(tmp_path):
    """STATE.md content is captured."""
    _write_state_md(tmp_path)
    state = get_operational_state(tmp_path)
    assert state["state_md_present"] is True
    assert "WT-9999-NNN" in state.get("state_md_content", "")


# ---------------------------------------------------------------------------
# build_map - identity and topology
# ---------------------------------------------------------------------------


def test_build_map_includes_identity(tmp_path):
    """Map contains destination root and motor link info."""
    _write_link(tmp_path, ticket_prefix="WT")
    content = build_map(tmp_path, max_bytes=204800)
    # WOT-2026-016p: la proyeccion es PII-safe - nombre presente, ruta ausente.
    assert tmp_path.resolve().name in content
    assert str(tmp_path.resolve()) not in content
    assert "destination-hosted" in content
    assert "Motor link:" in content
    assert "valid" in content


def test_build_map_identity_without_link(tmp_path):
    """Without link, identity shows standalone mode."""
    content = build_map(tmp_path, max_bytes=204800)
    assert "standalone" in content
    assert "absent" in content
    assert "not resolvable" in content


# ---------------------------------------------------------------------------
# build_map - operational state
# ---------------------------------------------------------------------------


def test_build_map_includes_ticket_info(tmp_path):
    """Active ticket metadata appears in the map."""
    _write_link(tmp_path)
    _write_work_plan(tmp_path)
    content = build_map(tmp_path, max_bytes=204800)
    assert "WT-9999-NNN" in content
    assert "APPROVED" in content


def test_build_map_no_ticket_shows_none(tmp_path):
    """When no ticket exists, shows 'none'."""
    _write_link(tmp_path)
    content = build_map(tmp_path, max_bytes=204800)
    assert "Active Ticket:" in content
    assert "**none**" in content or "none" in content


# ---------------------------------------------------------------------------
# build_map - git section
# ---------------------------------------------------------------------------


def test_build_map_no_git(tmp_path):
    """Map includes degraded git section when no repo."""
    _write_link(tmp_path)
    content = build_map(tmp_path, max_bytes=204800)
    assert "no git repository" in content or "Git State" in content


# ---------------------------------------------------------------------------
# build_map - byte budget truncation
# ---------------------------------------------------------------------------


def test_build_map_respects_byte_budget(tmp_path):
    """Map never exceeds max_bytes limit."""
    _write_link(tmp_path)
    _write_work_plan(tmp_path)
    content = build_map(tmp_path, max_bytes=1024)
    assert len(content.encode("utf-8")) <= 1024


def test_build_map_small_budget_preserves_identity(tmp_path):
    """Even with small budget, identity and state survive."""
    _write_link(tmp_path)
    _write_work_plan(tmp_path)
    _write_state_md(tmp_path)
    # Use budget large enough for identity + operational but small enough
    # to force truncation of lower-priority sections
    content = build_map(tmp_path, max_bytes=1024)
    # Identity must be there
    # WOT-2026-016p: la proyeccion es PII-safe - nombre presente, ruta ausente.
    assert tmp_path.resolve().name in content
    assert str(tmp_path.resolve()) not in content
    # Operational state must be there
    assert "WT-9999-NNN" in content
    assert "IN_PROGRESS" in content
    # Size must be within budget
    assert len(content.encode("utf-8")) <= 1024


# ---------------------------------------------------------------------------
# build_map - graphify absent
# ---------------------------------------------------------------------------


def test_build_map_no_graphify(tmp_path):
    """Absence of graphify-out/ does not crash or add graphify section."""
    _write_link(tmp_path)
    content = build_map(tmp_path, max_bytes=204800)
    assert "Graphify" not in content


# ---------------------------------------------------------------------------
# main() integration
# ---------------------------------------------------------------------------


def test_main_missing_link_returns_error(tmp_path, capsys):
    """--bootstrap without link gives clear error and non-zero exit."""
    exit_code = main(
        [
            "--bootstrap",
            "--project-root",
            str(tmp_path),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "not found or invalid" in captured.err


def test_main_generates_map(tmp_path, capsys):
    """--bootstrap with valid link generates destination_map.md."""
    _write_link(tmp_path)
    exit_code = main(
        [
            "--bootstrap",
            "--project-root",
            str(tmp_path),
        ]
    )
    assert exit_code == 0
    map_file = tmp_path / ".agent" / "context" / "destination_map.md"
    assert map_file.exists()
    content = map_file.read_text(encoding="utf-8")
    # WOT-2026-016p: la proyeccion es PII-safe - nombre presente, ruta ausente.
    assert tmp_path.resolve().name in content
    assert str(tmp_path.resolve()) not in content
    assert "Destination Context Map" in content


def test_main_respects_max_bytes(tmp_path, capsys):
    """--max-bytes flag limits output size."""
    _write_link(tmp_path)
    _write_work_plan(tmp_path)
    # Use 800 bytes — enough for identity + operational + partial git
    exit_code = main(
        [
            "--bootstrap",
            "--project-root",
            str(tmp_path),
            "--max-bytes",
            "800",
        ]
    )
    assert exit_code == 0
    map_file = tmp_path / ".agent" / "context" / "destination_map.md"
    content = map_file.read_text(encoding="utf-8")
    assert len(content.encode("utf-8")) <= 800


def test_main_invalid_project_root(tmp_path, capsys):
    """Non-existent project root returns error."""
    exit_code = main(
        [
            "--bootstrap",
            "--project-root",
            str(tmp_path / "nonexistent"),
        ]
    )
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "does not exist" in captured.err


# ---------------------------------------------------------------------------
# Regression: no graphify, no crash
# ---------------------------------------------------------------------------


def test_build_map_no_optional_files(tmp_path):
    """Map handles missing PROJECT.md, README, etc. gracefully."""
    _write_link(tmp_path)
    content = build_map(tmp_path, max_bytes=204800)
    # Should not crash, key sections present
    assert "Identity & Topology" in content
    assert "Operational State" in content


# ---------------------------------------------------------------------------
# _latest_handoff_blocked (HANDOFF_BLOCKED summary with resolution status)
# ---------------------------------------------------------------------------


def _write_events(tmp_path: Path, events: list[dict]) -> None:
    events_dir = tmp_path / ".agent" / "runtime" / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    lines = "\n".join(json.dumps(e) for e in events)
    (events_dir / "events.jsonl").write_text(lines + "\n", encoding="utf-8")


def test_handoff_blocked_unresolved(tmp_path):
    """A trailing HANDOFF_BLOCKED with no later activity is unresolved."""
    from scripts.destination_context import _latest_handoff_blocked

    _write_events(
        tmp_path,
        [
            {
                "event_type": "STATE_CHANGED",
                "ticket_id": "CTL-2026-001a",
                "sequence_number": 1,
            },
            {
                "event_type": "HANDOFF_BLOCKED",
                "ticket_id": "CTL-2026-001a",
                "sequence_number": 2,
                "payload": {"reason": "scope gate rejected"},
            },
        ],
    )
    result = _latest_handoff_blocked(tmp_path)
    assert result is not None
    assert result["ticket_id"] == "CTL-2026-001a"
    assert result["sequence"] == 2
    assert result["reason"] == "scope gate rejected"
    assert result["status"] == "unresolved"


def test_handoff_blocked_resolved_by_later_event(tmp_path):
    """Later lifecycle activity for the same ticket marks the block resolved."""
    from scripts.destination_context import _latest_handoff_blocked

    _write_events(
        tmp_path,
        [
            {
                "event_type": "HANDOFF_BLOCKED",
                "ticket_id": "CTL-2026-001a",
                "sequence_number": 5,
                "payload": {"reason": "stale checkpoint"},
            },
            {
                "event_type": "STATE_CHANGED",
                "ticket_id": "CTL-2026-001a",
                "sequence_number": 6,
            },
        ],
    )
    result = _latest_handoff_blocked(tmp_path)
    assert result is not None
    assert result["status"] == "resolved_by_STATE_CHANGED"


def test_handoff_blocked_absent_bus(tmp_path):
    """No bus file -> no hint (None), map must not crash."""
    from scripts.destination_context import _latest_handoff_blocked

    assert _latest_handoff_blocked(tmp_path) is None


# ---------------------------------------------------------------------------
# compute_motor_drift (WOT-2026-024j) — motor_sha staleness SIGNAL, never a gate
# ---------------------------------------------------------------------------


def _init_git_repo(root: Path) -> None:
    """Init a REAL (non-shallow) git repo with a working commit graph.

    WOT-2026-047j: la rama se fija con ``--initial-branch=main`` en vez de
    heredar el default del entorno. Sin esto, el nombre de la rama depende de
    ``init.defaultBranch``, que NO es el mismo en la maquina de desarrollo (donde
    suele estar en ``main``) que en CI (donde ausente => ``master``): el fixture
    creaba ``master`` y el ``git push origin main`` de ``_make_motor_repo``
    moria con ``src refspec main does not match any``, tumbando 10 tests que
    pasaban en local. El fixture debe fijar su propio universo, no leerlo del
    host.
    """
    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=root,
        capture_output=True,
        check=True,
    )


def _commit(root: Path, filename: str, content: str) -> str:
    """Write filename, commit it, and return the new commit sha."""
    (root / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", f"add {filename}"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_motor_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Build a real git repo with 2 commits and an origin/main reference.

    Returns (motor_root, old_sha, origin_main_sha).
    The origin is a bare repo so that ``origin/main`` resolves locally.
    """
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    _init_git_repo(motor_root)
    old_sha = _commit(motor_root, "a.txt", "1")
    head_sha = _commit(motor_root, "b.txt", "2")
    # WOT-2026-047j: create a bare origin so origin/main is resolvable.
    bare_origin = tmp_path / "origin.git"
    bare_origin.mkdir()
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main"],
        cwd=bare_origin,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=motor_root,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=motor_root,
        capture_output=True,
        check=True,
    )
    return motor_root, old_sha, head_sha


def test_compute_motor_drift_old_sha_gives_warn_with_count(tmp_path):
    """Guard 4: link_sha is a valid ancestor != origin/main -> WARN with commit count."""
    motor_root, old_sha, origin_main_sha = _make_motor_repo(tmp_path)
    link = {"motor_root": str(motor_root), "motor_sha": old_sha}

    warning = compute_motor_drift(link)

    assert warning is not None
    assert "1 commits detras de origin/main" in warning
    assert old_sha[:12] in warning
    assert origin_main_sha[:12] in warning


def test_compute_motor_drift_head_sha_no_warn(tmp_path):
    """Guard 3: link_sha == origin/main -> no drift, returns None."""
    motor_root, _old_sha, origin_main_sha = _make_motor_repo(tmp_path)
    link = {"motor_root": str(motor_root), "motor_sha": origin_main_sha}

    assert compute_motor_drift(link) is None


def test_compute_motor_drift_missing_sha_soft_warn(tmp_path):
    """Guard 1: motor_sha absent -> soft WARN, no crash."""
    motor_root, _old_sha, _head_sha = _make_motor_repo(tmp_path)
    link = {"motor_root": str(motor_root)}

    warning = compute_motor_drift(link)

    assert warning is not None
    assert "sin motor_sha" in warning


def test_compute_motor_drift_unknown_sentinel_soft_warn(tmp_path):
    """Guard 1: motor_sha == 'unknown' (old-installer sentinel) -> soft WARN."""
    motor_root, _old_sha, _head_sha = _make_motor_repo(tmp_path)
    link = {"motor_root": str(motor_root), "motor_sha": "unknown"}

    warning = compute_motor_drift(link)

    assert warning is not None
    assert "sin motor_sha" in warning


def test_compute_motor_drift_unresolvable_sha_soft_warn_no_crash(tmp_path):
    """Guard 2: motor_sha does not resolve in the motor repo -> soft WARN,
    NEVER a crash. This is the guard that exists because
    `git rev-list --count <bad-sha>..HEAD` raises `fatal: Invalid revision
    range` for an unresolvable sha (verified by probe before writing this
    guard) -- without guard 2, this call would blow up compute_motor_drift.
    """
    motor_root, _old_sha, _head_sha = _make_motor_repo(tmp_path)
    link = {"motor_root": str(motor_root), "motor_sha": "0" * 40}

    warning = compute_motor_drift(link)

    assert warning is not None
    assert "no resoluble" in warning


def test_compute_motor_drift_mutation_guard(tmp_path):
    """Mutation-to-prove (DoD c): if the sha comparison were removed and
    compute_motor_drift always returned None, this test goes red."""
    motor_root, old_sha, _head_sha = _make_motor_repo(tmp_path)
    link = {"motor_root": str(motor_root), "motor_sha": old_sha}

    assert compute_motor_drift(link) is not None


def test_compute_motor_drift_names_distance_and_sha(tmp_path):
    """WOT-2026-047j DoD(3): a stale motor fixture produces a WARN that
    NOMBRA la distancia (commit count) AND the consumed motor_sha, so
    gate failures can distinguish 'stale motor' from 'missing mechanism'."""
    motor_root, old_sha, _origin_main_sha = _make_motor_repo(tmp_path)
    link = {"motor_root": str(motor_root), "motor_sha": old_sha}

    warning = compute_motor_drift(link)

    assert warning is not None
    # Must name the distance (commit count).
    assert "1 commits detras de origin/main" in warning
    # Must name the consumed motor_sha.
    assert old_sha[:12] in warning
    # Must name origin/main.
    assert "origin/main" in warning


def test_compute_motor_drift_compares_origin_main_not_head(tmp_path):
    """WOT-2026-047j DoD(1): drift is measured against origin/main, not HEAD.
    If motor_sha == origin/main but HEAD is ahead (unpushed commits), no WARN."""
    motor_root, _old_sha, origin_main_sha = _make_motor_repo(tmp_path)
    # Add a third commit that is local-only (not pushed to origin).
    _commit(motor_root, "c.txt", "3")
    # motor_sha == origin_main_sha -> should NOT warn despite HEAD being ahead.
    link = {"motor_root": str(motor_root), "motor_sha": origin_main_sha}

    assert compute_motor_drift(link) is None


def test_main_bootstrap_emits_drift_warn_for_stale_link(tmp_path, capsys):
    """Full --bootstrap flow: a destination whose link pins an old motor_sha
    prints the drift WARN on stdout and exits 0 (signal, not a gate)."""
    motor_root, old_sha, _origin_main_sha = _make_motor_repo(tmp_path)

    config_dir = tmp_path / ".agent" / "config"
    config_dir.mkdir(parents=True)
    payload = {
        "motor_root": str(motor_root),
        "destination_root": str(tmp_path.resolve()),
        "motor_version": "9.17.1",
        "motor_sha": old_sha,
        "destination_id": tmp_path.name,
        "ticket_prefix": "WOT",
        "created_at": "2026-07-19T00:00:00+00:00",
        "manifest_version": "1.0",
    }
    (config_dir / "motor_destination_link.json").write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )

    exit_code = main(["--bootstrap", "--project-root", str(tmp_path)])

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "motor drift" in captured.out
    assert "1 commits detras de origin/main" in captured.out

    map_file = tmp_path / ".agent" / "context" / "destination_map.md"
    content = map_file.read_text(encoding="utf-8")
    assert "Motor drift" in content


def test_main_bootstrap_no_drift_warn_when_sha_matches_head(tmp_path, capsys):
    """A link pinned to the CURRENT origin/main must not print a drift WARN."""
    motor_root, _old_sha, origin_main_sha = _make_motor_repo(tmp_path)

    config_dir = tmp_path / ".agent" / "config"
    config_dir.mkdir(parents=True)
    payload = {
        "motor_root": str(motor_root),
        "destination_root": str(tmp_path.resolve()),
        "motor_version": "9.17.1",
        "motor_sha": origin_main_sha,
        "destination_id": tmp_path.name,
        "ticket_prefix": "WOT",
        "created_at": "2026-07-19T00:00:00+00:00",
        "manifest_version": "1.0",
    }
    (config_dir / "motor_destination_link.json").write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )

    exit_code = main(["--bootstrap", "--project-root", str(tmp_path)])

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "motor drift" not in captured.out


# ---------------------------------------------------------------------------
# compute_contract_surface_drift (WOT-2026-053a) -- el discriminante NO es
# "cuantos commits", es "¿divergio el CONTRATO que voy a leer?".
#
# Origen medido (2026-08-08): una sesion leyo prompts del checkout PRINCIPAL
# stale y volo un batch de 3 tickets contra un contrato obsoleto. El unico
# aviso existente vivia en el CIERRE (`prepush_check.run_principal_freshness_
# check`), que informa DESPUES de haber volado. Este avisa en el ARRANQUE.
#
# Por que por SUPERFICIE y no por umbral N de commits: un N seria un umbral en
# MESETA sin barrido (AGENTS.md lo prohibe) -- 1 commit puede cambiar el prompt
# de cierre y 50 pueden no tocar `prompts/`. El discriminante es BINARIO y no
# exige justificar ningun numero.
# ---------------------------------------------------------------------------


def test_contract_surface_drift_warns_when_a_prompt_diverges(tmp_path):
    """Un fichero de `prompts/` que difiere entre primary y HEAD -> WARN que lo NOMBRA.

    MUTACION: si el discriminante pasara a contar commits en vez de mirar
    superficies, este test seguiria verde por accidente; por eso asserta el
    NOMBRE del fichero divergente, no el hecho de que haya drift.
    """
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    _init_git_repo(motor_root)
    (motor_root / "prompts").mkdir()
    primary = _commit(motor_root, "prompts/contrato.md", "v1")
    _commit(motor_root, "prompts/contrato.md", "v2-DIVERGENTE")

    warn = compute_contract_surface_drift(motor_root, primary, ref="HEAD")

    assert warn is not None
    assert "prompts/contrato.md" in warn
    assert "contract surface drift" in warn


def test_contract_surface_drift_silent_when_only_noncontract_files_change(tmp_path):
    """27 commits que NO tocan superficie contractual son RUIDO, no senal.

    Este es el control negativo que justifica el diseno: sin el, el WARN se
    dispararia por cualquier avance del motor y entrenaria a ignorarlo.
    """
    motor_root = tmp_path / "motor"
    motor_root.mkdir()
    _init_git_repo(motor_root)
    (motor_root / "prompts").mkdir()
    (motor_root / "tests").mkdir()
    primary = _commit(motor_root, "prompts/contrato.md", "v1")
    _commit(motor_root, "tests/test_algo.py", "irrelevante")
    _commit(motor_root, "README.md", "tambien irrelevante")

    assert compute_contract_surface_drift(motor_root, primary, ref="HEAD") is None


def test_contract_surface_drift_is_signal_never_gate(tmp_path):
    """Un motor_root ilegible NO revienta y NO propaga: devuelve None.

    Misma politica que `compute_motor_drift` (WOT-2026-024j): es SENAL, nunca
    gate. Un guard que revienta por git es peor que uno que calla.
    """
    assert compute_contract_surface_drift(tmp_path / "no-existe", "deadbeef") is None


def test_write_map_skips_write_when_content_unchanged(tmp_path):
    """WOT-2026-068f DoD (a/c): write-if-changed no reescribe contenido identico."""
    context_dir = tmp_path / ".agent" / "context"
    path1 = _write_map(context_dir, "same content")
    mtime1 = path1.stat().st_mtime_ns

    path2 = _write_map(context_dir, "same content")
    mtime2 = path2.stat().st_mtime_ns

    assert path1 == path2
    assert mtime2 == mtime1, "el fichero se reescribio pese a contenido identico"


def test_write_map_writes_when_content_changes(tmp_path):
    """WOT-2026-068f DoD (d, control negativo): un cambio REAL si se escribe."""
    context_dir = tmp_path / ".agent" / "context"
    path = _write_map(context_dir, "version 1")
    assert path.read_text(encoding="utf-8") == "version 1"

    path = _write_map(context_dir, "version 2")
    assert path.read_text(encoding="utf-8") == "version 2"


def test_bootstrap_rerun_over_untracked_map_stays_clean(tmp_path):
    """WOT-2026-068f DoD (a), ruta productiva real: en un destino real el
    mapa esta SIEMPRE gitignored (`PROJECTIONS_GITIGNORE_ENTRIES`,
    `install_agent_system.py`), nunca tracked -- por eso el escenario que
    importa al DoD es "gitignored + --bootstrap repetido", no "tracked".
    Un fichero gitignored jamas aparece en `git status --porcelain`
    independientemente del guard write-if-changed; esta prueba fija que
    --bootstrap repetido sobre un destino real (mapa ignorado) nunca
    ensucia el arbol, que es la ruta que el contrato protege de verdad.

    NOTA (hallazgo declarado, fuera de alcance de este ticket): si alguien
    comete el mapa a mano (fuera del flujo de instalacion canonico), el
    contenido de `build_map()` incluye el propio estado dirty/clean del
    arbol, lo que crea un bucle auto-referencial (escribir el mapa cambia
    el estado que el mapa describe) que write-if-changed NO resuelve por
    si solo -- verificado con un probe manual durante la verificacion de
    este ticket. Es un defecto real pero de un escenario que la via
    elegida (runtime gitignorado) hace inalcanzable en produccion; se
    declara aqui en vez de ampliar el alcance de este ticket (STOP de
    degeneracion, AGENTS.md) -- candidato a ficha propia si algun destino
    real llega a trackear el mapa por error.
    """
    _write_link(tmp_path)
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=tmp_path,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=tmp_path, capture_output=True
    )
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text(".agent/context/destination_map.md\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init with gitignored map"],
        cwd=tmp_path,
        capture_output=True,
    )

    map_path = tmp_path / ".agent" / "context" / "destination_map.md"
    exit_code = main(["--bootstrap", "--project-root", str(tmp_path)])
    assert exit_code == 0
    assert map_path.exists()
    exit_code = main(["--bootstrap", "--project-root", str(tmp_path)])
    assert exit_code == 0

    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert status.stdout.strip() == "", (
        "el arbol quedo sucio tras --bootstrap repetido sobre un destino "
        "real con el mapa gitignored (regresion WOT-2026-068f)"
    )


# ---------------------------------------------------------------------------
# compute_agents_drift (WOT-2026-137b, DoD 8): senal WARN, nunca gate, de la deriva
# del agents.json del destino frente al del motor. Lee, no escribe.
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent
_AGENTS_CONFIG_CLI = _REPO_ROOT / ".agent" / "agents_config.py"
_REAL_MOTOR_AGENTS = json.loads(
    (_REPO_ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
)


def _agents_json(
    schema: object = "1.4", roles: tuple[str, ...] = ("builder", "revisor")
) -> dict:
    return {
        "schema_version": schema,
        "backends": {"claude": {}},
        "role_mapping": {role: {"backend": "claude"} for role in roles},
    }


def _write_agents(root: Path, data: object | bytes | None) -> Path:
    cfg = root / ".agent" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    path = cfg / "agents.json"
    if data is None:
        return path
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    return path


def _drift_pair(tmp_path: Path, motor: dict, dest: object | bytes | None):
    """Motor y destino sinteticos con su link; devuelve (destino, link, ficheros)."""
    motor_root, dest_root = tmp_path / "motor", tmp_path / "destino"
    motor_file = _write_agents(motor_root, motor)
    dest_file = _write_agents(dest_root, dest)
    return dest_root, {"motor_root": str(motor_root)}, (motor_file, dest_file)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_agents_drift_silent_when_destination_matches_motor(tmp_path):
    dest, link, _ = _drift_pair(tmp_path, _agents_json(), _agents_json())
    assert compute_agents_drift(dest, link) == []


def test_agents_drift_older_schema_and_missing_roles_names_both_with_command(tmp_path):
    dest, link, _ = _drift_pair(
        tmp_path, _agents_json("1.4"), {"schema_version": "1.2", "backends": {}}
    )
    lines = compute_agents_drift(dest, link)
    assert lines[0].startswith("[WARN] agents.json drift:")
    assert "schema_version destino=1.2 motor=1.4" in lines[0]
    assert "builder,revisor" in lines[0]
    hints = [line for line in lines if line.startswith("[HINT]")]
    assert any(
        "agents_config.py" in h and "--migrate --dry-run --project-root" in h
        for h in hints
    )
    assert any("host_install_integration.md" in h for h in hints)


def test_agents_drift_missing_role_with_current_schema_has_no_migrate_hint(tmp_path):
    """El migrate no siembra revisor: no se recomienda un comando que no lo arregla."""
    dest, link, _ = _drift_pair(
        tmp_path, _agents_json("1.4"), _agents_json("1.4", roles=("builder",))
    )
    lines = compute_agents_drift(dest, link)
    assert "roles del motor sin declarar en role_mapping: revisor" in lines[0]
    assert "schema_version" not in lines[0]
    assert not any("--migrate" in line for line in lines)


def test_agents_drift_reviewer_is_not_counted_as_revisor(tmp_path):
    """Sin alias (C3 no autorizado): `reviewer` no cubre el rol `revisor`."""
    dest_cfg = _agents_json("1.4", roles=("builder", "reviewer"))
    dest, link, _ = _drift_pair(tmp_path, _agents_json("1.4"), dest_cfg)
    assert "revisor" in compute_agents_drift(dest, link)[0]


@pytest.mark.parametrize(
    ("dest_schema", "motor_schema", "expect_warn"),
    [
        ("1.10", "1.4", False),  # token completo: 1.10 > 1.4, no es "1.1 < 1.4"
        ("1.4", "1.10", True),
        ("1.4.0", "1.4", False),
        ("1.4", "1.4.0", False),  # 1.4 == 1.4.0: rellenar con ceros, no comparar tuplas
        ("1.5", "1.4", False),  # mayor que el motor: no es "menor"
        ("1.3", "1.4", True),
    ],
)
def test_agents_drift_schema_compares_full_tokens(
    tmp_path, dest_schema, motor_schema, expect_warn
):
    dest, link, _ = _drift_pair(
        tmp_path, _agents_json(motor_schema), _agents_json(dest_schema)
    )
    lines = compute_agents_drift(dest, link)
    assert bool(lines) is expect_warn
    if expect_warn:
        assert "schema_version destino=" in lines[0]


@pytest.mark.parametrize("bad", ["1.4abc", 1.4, None, "", "v1.4", ["1.4"]])
def test_agents_drift_unreadable_schema_version_warns_instead_of_passing(tmp_path, bad):
    assert _schema_tuple(bad) is None
    dest, link, _ = _drift_pair(tmp_path, _agents_json(), _agents_json(bad))
    assert (
        "schema_version del destino no legible" in compute_agents_drift(dest, link)[0]
    )


@pytest.mark.parametrize(
    ("content", "cause"),
    [
        (None, "ausente"),
        (b"", "JSONDecodeError"),
        (b'{"schema_version": "1.4"', "JSONDecodeError"),
        (b"\xef\xbb\xbf" + json.dumps(_agents_json()).encode(), "JSONDecodeError"),
        (b'{"a": "\xe9"}', "UnicodeDecodeError"),
        (b"[]", "la raiz no es un objeto JSON"),
        (b'"x"', "la raiz no es un objeto JSON"),
        (b"null", "la raiz no es un objeto JSON"),
        (b"[" * 200000 + b"]" * 200000, "RecursionError"),
    ],
    ids=[
        "ausente",
        "vacio",
        "truncado",
        "bom",
        "no-utf8",
        "lista",
        "cadena",
        "null",
        "anidado",
    ],
)
def test_agents_drift_unreadable_destination_gives_one_warn_and_never_raises(
    tmp_path, content, cause
):
    dest, link, files = _drift_pair(tmp_path, _agents_json(), content)
    before = _sha(files[1]) if files[1].exists() else None
    lines = compute_agents_drift(dest, link)
    assert len(lines) == 1
    assert lines[0].startswith(
        "[WARN] agents.json drift: config/agents.json del destino"
    )
    assert cause in lines[0]
    assert (_sha(files[1]) if files[1].exists() else None) == before


def _motor_without(field: str, value: object = None, *, drop: bool = False) -> dict:
    """agents.json del motor sano al que se le estropea UN campo."""
    motor = _agents_json("1.4")
    if drop:
        motor.pop(field)
    else:
        motor[field] = value
    return motor


@pytest.mark.parametrize(
    ("motor", "cause"),
    [
        (
            _motor_without("schema_version", "1.4abc"),
            "schema_version del motor ilegible (formato invalido)",
        ),
        (
            _motor_without("schema_version", drop=True),
            "schema_version del motor ausente",
        ),
        (
            _motor_without("schema_version", 1.4),
            "schema_version del motor ilegible (float)",
        ),
        (
            _motor_without("schema_version", None),
            "schema_version del motor ilegible (NoneType)",
        ),
        (_motor_without("role_mapping", drop=True), "role_mapping del motor ausente"),
        (
            _motor_without("role_mapping", ["builder"]),
            "role_mapping del motor ilegible (list)",
        ),
        (
            _motor_without("role_mapping", "builder"),
            "role_mapping del motor ilegible (str)",
        ),
        (_motor_without("role_mapping", {}), "role_mapping del motor vacio"),
    ],
    ids=[
        "schema-malformado",
        "schema-ausente",
        "schema-numero",
        "schema-null",
        "roles-ausentes",
        "roles-lista",
        "roles-cadena",
        "roles-vacio",
    ],
)
def test_agents_drift_unusable_motor_reference_is_a_warn_not_silence(
    tmp_path, motor, cause
):
    """Un motor LEGIBLE con contenido inutilizable no puede leerse como "sin deriva".

    El destino es identico al motor sano: el unico fallo es la referencia, y antes de
    este arreglo devolvia [] en estas formas (falso negativo de la ronda 1).
    """
    dest, link, _ = _drift_pair(tmp_path, motor, _agents_json("1.4"))
    lines = compute_agents_drift(dest, link)
    assert [line.startswith("[WARN]") for line in lines] == [True]
    assert "referencia del motor no comparable (" in lines[0]
    assert cause in lines[0]


def test_agents_drift_unusable_motor_reference_leaks_no_content(tmp_path):
    marker = "MARCA-NO-IMPRIMIR"
    motor = _agents_json("1.4")
    motor["schema_version"] = marker
    dest, link, _ = _drift_pair(tmp_path, motor, _agents_json("1.4"))
    assert marker not in "\n".join(compute_agents_drift(dest, link))


def test_agents_drift_keeps_the_roles_dimension_when_motor_schema_is_unusable(tmp_path):
    dest, link, _ = _drift_pair(
        tmp_path,
        _motor_without("schema_version", "1.4abc"),
        _agents_json("1.4", roles=("builder",)),
    )
    lines = compute_agents_drift(dest, link)
    warns = [line for line in lines if line.startswith("[WARN]")]
    assert len(warns) == 1
    assert "referencia del motor no comparable (schema_version del motor" in warns[0]
    assert "roles del motor sin declarar en role_mapping: revisor" in warns[0]


def test_agents_drift_keeps_the_schema_dimension_when_motor_roles_are_unusable(
    tmp_path,
):
    dest, link, _ = _drift_pair(
        tmp_path,
        _motor_without("role_mapping", drop=True),
        {"schema_version": "1.2", "backends": {}},
    )
    lines = compute_agents_drift(dest, link)
    warns = [line for line in lines if line.startswith("[WARN]")]
    assert len(warns) == 1
    assert (
        "referencia del motor no comparable (role_mapping del motor ausente)"
        in warns[0]
    )
    assert "schema_version destino=1.2 motor=1.4" in warns[0]
    assert any("--migrate --dry-run --project-root" in line for line in lines)


def test_agents_drift_both_motor_fields_unusable_is_still_one_warn_line(tmp_path):
    motor = {"backends": {}}
    dest, link, _ = _drift_pair(tmp_path, motor, _agents_json("1.4"))
    lines = compute_agents_drift(dest, link)
    assert len(lines) == 1
    assert (
        "schema_version del motor ausente; role_mapping del motor ausente" in lines[0]
    )


def test_agents_drift_healthy_motor_adds_no_reference_warning(tmp_path):
    """Control negativo: motor sano, destino sano -> ninguna linea nueva."""
    dest, link, _ = _drift_pair(tmp_path, _agents_json("1.4"), _agents_json("1.4"))
    assert compute_agents_drift(dest, link) == []
    dest2 = tmp_path / "otro"
    _write_agents(dest2, _agents_json("1.2"))
    assert all(
        "referencia del motor" not in line for line in compute_agents_drift(dest2, link)
    )


def test_main_bootstrap_unusable_motor_reference_keeps_rc(tmp_path, capsys):
    """Por la ruta productiva: motor con schema ilegible -> WARN en stdout y rc 0."""
    motor_root = tmp_path / "motor"
    _write_agents(motor_root, _motor_without("schema_version", "1.4abc"))
    dest = _bootstrap_destination(tmp_path, _agents_json("1.4"))
    link_path = dest / ".agent" / "config" / "motor_destination_link.json"
    link = json.loads(link_path.read_text(encoding="utf-8"))
    link["motor_root"] = str(motor_root)
    link_path.write_text(json.dumps(link), encoding="utf-8")
    assert main(["--bootstrap", "--project-root", str(dest)]) == 0
    assert "referencia del motor no comparable" in capsys.readouterr().out


def test_agents_drift_motor_side_failures_are_one_warn(tmp_path):
    dest = tmp_path / "destino"
    _write_agents(dest, _agents_json())
    assert "link sin motor_root" in compute_agents_drift(dest, {})[0]
    missing_motor = {"motor_root": str(tmp_path / "no_motor")}
    lines = compute_agents_drift(dest, missing_motor)
    assert len(lines) == 1
    assert "agents.json del motor esta ausente" in lines[0]


def test_agents_drift_never_raises_even_if_the_comparison_blows_up(tmp_path):
    dest, link, _ = _drift_pair(tmp_path, _agents_json(), _agents_json("1.2"))
    with patch(
        "scripts.destination_context._agents_drift_problems", side_effect=RuntimeError
    ):
        lines = compute_agents_drift(dest, link)
    assert lines == [
        "[WARN] agents.json drift: no se pudo calcular la deriva de agents.json"
    ]


def test_agents_drift_is_read_only(tmp_path):
    dest, link, files = _drift_pair(tmp_path, _agents_json("1.4"), _agents_json("1.2"))
    before = [_sha(f) for f in files]
    assert compute_agents_drift(dest, link)
    assert [_sha(f) for f in files] == before
    assert sorted(p.name for p in files[1].parent.iterdir()) == ["agents.json"]


def _bootstrap_destination(tmp_path: Path, agents: object | bytes | None) -> Path:
    """Destino con link valido apuntando al motor REAL (este checkout)."""
    dest = tmp_path / "destino"
    _write_agents(dest, agents)
    payload = {
        "motor_root": str(_REPO_ROOT),
        "destination_root": str(dest),
        "motor_version": "9.17.1",
        "motor_sha": "unknown",
        "destination_id": "destino",
        "ticket_prefix": "WOT",
        "created_at": "2026-07-19T00:00:00+00:00",
        "manifest_version": "1.0",
    }
    (dest / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    return dest


def test_main_bootstrap_prints_agents_drift_on_stdout_only_and_keeps_rc(
    tmp_path, capsys
):
    dest = _bootstrap_destination(tmp_path, {"schema_version": "1.2", "backends": {}})
    assert main(["--bootstrap", "--project-root", str(dest)]) == 0
    out = capsys.readouterr().out
    assert "[WARN] agents.json drift: schema_version destino=1.2" in out
    assert "[HINT] actualiza el schema" in out
    map_text = (dest / ".agent" / "context" / "destination_map.md").read_text(
        encoding="utf-8"
    )
    assert "agents.json drift" not in map_text


def test_main_bootstrap_rc_is_unchanged_for_an_unreadable_agents_json(tmp_path, capsys):
    dest = _bootstrap_destination(tmp_path, b"\xef\xbb\xbf{")
    assert main(["--bootstrap", "--project-root", str(dest)]) == 0
    assert "agents.json drift: config/agents.json del destino ilegible" in (
        capsys.readouterr().out
    )


def test_main_bootstrap_silent_for_a_destination_that_equals_the_motor(
    tmp_path, capsys
):
    dest = _bootstrap_destination(tmp_path, _REAL_MOTOR_AGENTS)
    assert main(["--bootstrap", "--project-root", str(dest)]) == 0
    assert "agents.json drift" not in capsys.readouterr().out


def test_agents_drift_reads_what_the_real_migrate_produced(tmp_path):
    """Consumidor encadenado: la salida REAL de `agents_config.py --migrate` (C1).

    Productor: el CLI real migra un agents.json 1.0 del destino. Consumidor: la senal
    lee ese fichero tal cual lo dejo el productor (no un fixture escrito a mano).
    Antes del migrate avisa del schema; despues ya no, y los roles que el migrate no
    siembra (revisor, entre otros) siguen avisando.
    """
    legacy = {
        "schema_version": "1.0",
        "backends": {
            "opencode": {
                "executable": "opencode",
                "args": ["run"],
                "discovery": {"method": "path_only"},
            }
        },
        "role_assignments": {"BUILDER": "opencode"},
    }
    dest = tmp_path / "destino"
    cfg = _write_agents(dest, legacy)
    link = {"motor_root": str(_REPO_ROOT)}
    motor_schema = _REAL_MOTOR_AGENTS["schema_version"]

    before = compute_agents_drift(dest, link)
    assert f"schema_version destino=1.0 motor={motor_schema}" in before[0]

    env = {k: v for k, v in os.environ.items() if k != "AGENT_PROJECT_ROOT"}
    done = subprocess.run(
        [
            sys.executable,
            str(_AGENTS_CONFIG_CLI),
            "--migrate",
            "--project-root",
            str(dest),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(cfg.read_text(encoding="utf-8"))["schema_version"] == motor_schema

    after = compute_agents_drift(dest, link)
    assert after, "el migrate no siembra revisor: debe seguir avisando de los roles"
    assert "schema_version" not in after[0]
    assert "revisor" in after[0]
    assert not any("--migrate" in line for line in after)


# =============================================================================
# WOT-2026-201a: Barrera de arranque para una raiz de motor BARE (m-01..m-15)
# =============================================================================


def _make_bare_motor_fixture(
    tmp_path: Path, *, head_origin_diff: bool = True
) -> tuple[Path, str, str]:
    """Crea un fixture de raiz bare con 2 commits y ref origin/main (WOT-2026-201a).

    Returns (bare_root, head_sha, origin_main_sha).
    """
    bare_root = tmp_path / "motor_bare"
    bare_root.mkdir()
    _init_git_repo(bare_root)
    c1 = _commit(bare_root, "a.txt", "1")
    c2 = _commit(bare_root, "b.txt", "2")
    origin_sha = c1 if head_origin_diff else c2
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", origin_sha],
        cwd=bare_root,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "core.bare", "true"],
        cwd=bare_root,
        capture_output=True,
        check=True,
    )
    is_bare = subprocess.run(
        ["git", "-C", str(bare_root), "rev-parse", "--is-bare-repository"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert is_bare.stdout.strip() == "true"
    return bare_root, c2, origin_sha


def test_bare_root_warning_m01_m02_m03_diff_hashes(tmp_path):
    """m-01, m-02, m-03: Raiz bare con HEAD != origin/main emite [WARN] motor_root bare con hashes truncados a 7."""
    bare_root, head_sha, origin_sha = _make_bare_motor_fixture(
        tmp_path, head_origin_diff=True
    )
    warn = _bare_root_warning({"motor_root": str(bare_root)})
    assert warn is not None
    assert "[WARN] motor_root bare" in warn
    assert f"HEAD={head_sha[:7]}" in warn
    assert f"origin/main={origin_sha[:7]}" in warn
    assert "git status no funciona" in warn
    assert "prompts y scripts se leen del worktree propio" in warn


def test_bare_root_warning_m04_equal_hashes_returns_none(tmp_path):
    """m-04: Raiz bare con HEAD == origin/main sigue emitiendo [WARN]."""
    bare_root, head_sha, origin_sha = _make_bare_motor_fixture(
        tmp_path, head_origin_diff=False
    )
    assert head_sha == origin_sha
    warn = _bare_root_warning({"motor_root": str(bare_root)})
    assert warn is not None
    assert "[WARN] motor_root bare" in warn
    assert f"HEAD={head_sha[:7]}" in warn
    assert f"origin/main={origin_sha[:7]}" in warn


def test_bare_root_warning_m05_missing_origin_ref_warns_no_verificable(tmp_path):
    """m-05: Raiz bare sin ref origin/main devuelve un WARN con [WARN] motor_root bare y no verificable."""
    bare_root = tmp_path / "bare_no_origin"
    bare_root.mkdir()
    _init_git_repo(bare_root)
    _commit(bare_root, "a.txt", "1")
    subprocess.run(
        ["git", "config", "core.bare", "true"],
        cwd=bare_root,
        capture_output=True,
        check=True,
    )
    warn = _bare_root_warning({"motor_root": str(bare_root)})
    assert warn is not None
    assert "[WARN] motor_root bare" in warn
    assert "no verificable" in warn


def test_bare_root_warning_m06_empty_repo_warns_no_verificable(tmp_path):
    """m-06: Raiz bare sin ningun commit (HEAD no resoluble) devuelve [WARN] motor_root bare y no verificable."""
    bare_root = tmp_path / "bare_empty"
    bare_root.mkdir()
    _init_git_repo(bare_root)
    subprocess.run(
        ["git", "config", "core.bare", "true"],
        cwd=bare_root,
        capture_output=True,
        check=True,
    )
    warn = _bare_root_warning({"motor_root": str(bare_root)})
    assert warn is not None
    assert "[WARN] motor_root bare" in warn
    assert "no verificable" in warn


def test_bare_root_warning_m07_normal_repo_returns_none(tmp_path):
    """m-07: Repo normal (core.bare false) con HEAD distinto de origin/main devuelve None."""
    repo_root = tmp_path / "normal_repo"
    repo_root.mkdir()
    _init_git_repo(repo_root)
    c1 = _commit(repo_root, "a.txt", "1")
    _commit(repo_root, "b.txt", "2")
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", c1],
        cwd=repo_root,
        capture_output=True,
        check=True,
    )
    warn = _bare_root_warning({"motor_root": str(repo_root)})
    assert warn is None


def test_bare_root_warning_m08_linked_worktree_returns_none(tmp_path):
    """m-08: Un worktree enlazado de la raiz bare (motor_root apunta al worktree) devuelve None."""
    bare_root, _, _ = _make_bare_motor_fixture(tmp_path, head_origin_diff=True)
    wt_path = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", str(wt_path), "HEAD"],
        cwd=bare_root,
        capture_output=True,
        check=True,
    )
    warn = _bare_root_warning({"motor_root": str(wt_path)})
    assert warn is None


def test_bare_root_warning_m09_nonexistent_root_returns_none(tmp_path):
    """m-09: motor_root inexistente devuelve None y no lanza."""
    warn = _bare_root_warning({"motor_root": str(tmp_path / "nonexistent")})
    assert warn is None


def test_bare_root_warning_m10_not_a_git_repo_returns_none(tmp_path):
    """m-10: motor_root que existe pero no es un repo git devuelve None y no lanza."""
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    warn = _bare_root_warning({"motor_root": str(empty_dir)})
    assert warn is None


def test_bare_root_warning_m11_git_timeout_returns_none(tmp_path, monkeypatch):
    """m-11: Un timeout del subproceso git devuelve None y no lanza."""
    bare_root, _, _ = _make_bare_motor_fixture(tmp_path, head_origin_diff=True)

    def _timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=10)

    monkeypatch.setattr(subprocess, "run", _timeout)
    warn = _bare_root_warning({"motor_root": str(bare_root)})
    assert warn is None


def test_bare_root_warning_m12_git_missing_returns_none(tmp_path, monkeypatch):
    """m-12: La ausencia del ejecutable git devuelve None y no lanza."""
    bare_root, _, _ = _make_bare_motor_fixture(tmp_path, head_origin_diff=True)

    def _missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", _missing)
    warn = _bare_root_warning({"motor_root": str(bare_root)})
    assert warn is None


def test_bare_root_warning_m13_no_commit_count_and_no_rev_list(tmp_path, monkeypatch):
    """m-13: El aviso no cuenta commits: no contiene 'commits detras' y no invoca git rev-list."""
    bare_root, _, _ = _make_bare_motor_fixture(tmp_path, head_origin_diff=True)
    recorded_cmds: list[list[str]] = []
    real_run = subprocess.run

    def _spy_run(cmd, *args, **kwargs):
        recorded_cmds.append(cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy_run)
    warn = _bare_root_warning({"motor_root": str(bare_root)})
    assert warn is not None
    assert "commits detras" not in warn
    for cmd in recorded_cmds:
        assert "rev-list" not in cmd


def test_bare_root_warning_m14_print_summary_wiring(tmp_path, capsys):
    """m-14: La funcion esta cableada en el arranque: _print_summary imprime el aviso."""
    bare_root, _, _ = _make_bare_motor_fixture(tmp_path, head_origin_diff=True)
    dest = tmp_path / "dest"
    dest.mkdir()
    link = {"motor_root": str(bare_root), "motor_sha": "unknown"}
    _print_summary(dest, link, dest / "map.md", "content")
    out = capsys.readouterr().out
    assert "[WARN] motor_root bare" in out


def test_bare_root_warning_m15_bootstrap_productive_route(tmp_path):
    """m-15: Por la ruta productiva el arranque imprime el aviso y su exit code es 0 (y 0 avisos en repo normal)."""
    bare_root, _, _ = _make_bare_motor_fixture(tmp_path, head_origin_diff=True)
    dest_bare = tmp_path / "dest_bare"
    dest_bare.mkdir()
    config_dir = dest_bare / ".agent" / "config"
    config_dir.mkdir(parents=True)
    link_bare = {"motor_root": str(bare_root), "motor_sha": "unknown"}
    (config_dir / "motor_destination_link.json").write_text(
        json.dumps(link_bare), encoding="utf-8"
    )
    cmd_bare = [
        sys.executable,
        str(Path("scripts/destination_context.py").resolve()),
        "--bootstrap",
        "--project-root",
        str(dest_bare),
    ]
    res_bare = subprocess.run(cmd_bare, capture_output=True, text=True, check=False)
    assert res_bare.returncode == 0
    assert "[WARN] motor_root bare" in res_bare.stdout

    # Control positivo con fixture repo normal (core.bare false)
    normal_root = tmp_path / "normal_root"
    normal_root.mkdir()
    _init_git_repo(normal_root)
    c1 = _commit(normal_root, "a.txt", "1")
    _commit(normal_root, "b.txt", "2")
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", c1],
        cwd=normal_root,
        capture_output=True,
        check=True,
    )
    dest_norm = tmp_path / "dest_norm"
    dest_norm.mkdir()
    config_dir_norm = dest_norm / ".agent" / "config"
    config_dir_norm.mkdir(parents=True)
    link_norm = {"motor_root": str(normal_root), "motor_sha": "unknown"}
    (config_dir_norm / "motor_destination_link.json").write_text(
        json.dumps(link_norm), encoding="utf-8"
    )
    cmd_norm = [
        sys.executable,
        str(Path("scripts/destination_context.py").resolve()),
        "--bootstrap",
        "--project-root",
        str(dest_norm),
    ]
    res_norm = subprocess.run(cmd_norm, capture_output=True, text=True, check=False)
    assert res_norm.returncode == 0
    assert "[WARN] motor_root bare" not in res_norm.stdout
