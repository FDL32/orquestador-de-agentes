"""Contract tests for the read-only repositioning adviser."""

import json
from pathlib import Path

from scripts.flight.plan_reposicion import build_plan, render_markdown


def _inputs(tmp_path: Path, rows: str = "") -> tuple[Path, Path, Path]:
    registry = tmp_path / "session_registry.json"
    registry.write_text(
        json.dumps(
            {"sessions": [{"code": "IM-1", "role": "implantacion", "status": "active"}]}
        ),
        encoding="utf-8",
    )
    backlog = tmp_path / "backlog.md"
    backlog.write_text(
        rows
        or "| ticket | title | scope | state | depends on | reactivation |\n|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    fichas = tmp_path / "fichas"
    fichas.mkdir()
    return registry, backlog, fichas


def test_quota_uncertain_blocks_and_has_no_candidates(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(tmp_path)
    plan = build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota=None,
        read_at="2026-12-10T18:00:00Z",
    )
    assert plan["estado"] == "BLOQUEADO_CUPO"
    assert plan["candidatos"] == []


def test_frozen_plan_expires_and_is_advisory(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(tmp_path)
    plan = build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota={"estado": "OK"},
        read_at="2026-12-10T18:00:00Z",
        p40_active=True,
    )
    rendered = render_markdown(plan)
    assert plan["estado"] == "INFORMATIVO"
    assert plan["caduca_at"] == "2026-12-10T19:00:00Z"
    assert "NO AUTORIZA NADA" in rendered
    assert "<THREAD_ID>" in rendered
    assert "sin candidato" in rendered


def test_registry_read_retry_is_recorded(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(tmp_path)
    calls = 0

    def reader(path: Path):
        nonlocal calls
        calls += 1
        value = json.loads(path.read_text(encoding="utf-8"))
        if calls == 1:
            path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        return value

    plan = build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota={"estado": "OK"},
        read_at="2026-12-10T18:00:00Z",
        registry_reader=reader,
    )
    assert plan["reintentos_lectura"] == 1
    assert calls == 2


def test_liveness_and_p10_are_separate_blocks(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(tmp_path)
    plan = build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota={"estado": "OK"},
        read_at="2026-12-10T18:00:00Z",
    )
    assert "vivacidad_confirmada" in plan
    assert "ocupacion_P10" in plan
    assert plan["vivacidad_confirmada"] == plan["ocupacion_P10"]
