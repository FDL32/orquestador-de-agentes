"""Contract tests for the read-only repositioning adviser."""

import json
from pathlib import Path

import pytest
from scripts.flight import cola_apta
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
    registry.write_text(
        json.dumps(
            {
                "sessions": [
                    {"code": "IM-1", "role": "implantacion", "status": "ACTIVA"},
                    {
                        "code": "CO-1",
                        "role": "coordinadora",
                        "status": "ACTIVA",
                        "p10": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    plan = build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota={"estado": "OK"},
        read_at="2026-12-10T18:00:00Z",
    )
    assert "vivacidad_confirmada" in plan
    assert "ocupacion_P10" in plan
    assert plan["vivacidad_confirmada"]["count"] == 1
    assert plan["ocupacion_P10"]["count"] == 1
    assert plan["vivacidad_confirmada"]["sesiones"] != plan["ocupacion_P10"]["sesiones"]


def test_quota_measurement_error_is_fail_closed(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(tmp_path)

    def measure():
        from scripts.flight.quota_gate import NoMedidoError

        raise NoMedidoError("fixture")

    plan = build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        read_at="2026-12-10T18:00:00Z",
        quota_measure=measure,
    )
    assert plan["estado"] == "BLOQUEADO_CUPO"
    assert plan["candidatos"] == []


def test_schema_v2_quota_ok_allows_an_advisory_plan(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(tmp_path)

    def measure():
        return {
            "QUOTA_JSON_SCHEMA": 2,
            "rc_info": 0,
            "accounts": [{"cuenta": "codex", "calidad_medida": "OK"}],
        }

    plan = build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        read_at="2026-12-10T18:00:00Z",
        quota_measure=measure,
    )
    assert plan["estado"] == "PLAN"


def test_adviser_does_not_mutate_registry_or_backlog(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(tmp_path)
    before = {path: path.read_bytes() for path in (registry, backlog)}
    build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota={"estado": "OK"},
        read_at="2026-12-10T18:00:00Z",
    )
    assert {path: path.read_bytes() for path in (registry, backlog)} == before


def test_adviser_has_no_write_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry, backlog, fichas = _inputs(tmp_path)
    original_open = Path.open

    def forbidden(*args, **kwargs):
        raise AssertionError("write path invoked")

    def guarded_open(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in ("w", "a", "+", "x")):
            raise AssertionError("write path invoked")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", forbidden)
    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(json, "dump", forbidden)
    build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota={"estado": "OK"},
        read_at="2026-12-10T18:00:00Z",
    )


def test_tiene_brief_is_unchanged_after_advisory(tmp_path: Path) -> None:
    registry, backlog, fichas = _inputs(
        tmp_path,
        rows=(
            "| ticket | title | scope | state | depends on | reactivation |\n"
            "|---|---|---|---|---|---|\n"
            "| WOT-2026-999a | candidato | IM | pending | - | - |\n"
        ),
    )
    before = cola_apta.cola_apta(backlog, registry, fichas)
    assert before
    build_plan(
        registry_path=registry,
        backlog_path=backlog,
        fichas_dir=fichas,
        quota={"estado": "OK"},
        read_at="2026-12-10T18:00:00Z",
    )
    after = cola_apta.cola_apta(backlog, registry, fichas)
    assert [row["tiene_brief"] for row in before] == [
        row["tiene_brief"] for row in after
    ]
