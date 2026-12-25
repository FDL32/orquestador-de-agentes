#!/usr/bin/env python3
"""WOT-2026-192b: tests for startup context measurement by role.

Covers invariant clauses D1-D7 (and aliases M1-M7).
Hermetic: fixtures are generated in tmp_path, never touching ~/.claude, ~/.codex, or live db.
Pure ASCII encoding only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from scripts.flight import measure_startup_context as msc


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_claude_fixture(
    path: Path,
    records: list[dict],
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(r) for r in records) + "\n"
    path.write_text(content, encoding="utf-8")
    return path


def _make_codex_fixture(
    path: Path,
    records: list[dict],
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(r) for r in records) + "\n"
    path.write_text(content, encoding="utf-8")
    return path


def _make_opencode_db(
    path: Path,
    sessions: list[dict],
    messages: list[dict],
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            directory TEXT,
            title TEXT,
            time_created TEXT,
            parent_id TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE message (
            session_id TEXT,
            time_created TEXT,
            data TEXT
        )
        """
    )
    for s in sessions:
        cur.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?)",
            (
                s["id"],
                s.get("directory", ""),
                s.get("title", ""),
                str(s.get("time_created", "")),
                s.get("parent_id"),
            ),
        )
    for m in messages:
        cur.execute(
            "INSERT INTO message VALUES (?, ?, ?)",
            (
                m["session_id"],
                str(m.get("time_created", "")),
                json.dumps(m["data"])
                if isinstance(m["data"], dict)
                else str(m["data"]),
            ),
        )
    conn.commit()
    conn.close()
    return path


def test_d1_solo_lectura(tmp_path: Path):
    """D1: El medidor sobre fixtures en tmp no modifica nada ni altera hashes."""
    claude_f = _make_claude_fixture(
        tmp_path / "claude" / "proj-implantador-1" / "session1.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T12:00:00Z",
                "message": {
                    "id": "msg_c1",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_creation_input_tokens": 100,
                        "cache_read_input_tokens": 200,
                    },
                },
            }
        ],
    )
    codex_f = _make_codex_fixture(
        tmp_path / "codex" / "rollout1.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "codex_1",
                    "cwd": "C:/repo/flight-orquestadora-3-main",
                    "timestamp": "2026-10-30T12:01:00Z",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 1500,
                            "cached_input_tokens": 300,
                            "cache_write_input_tokens": 50,
                        }
                    },
                },
            },
        ],
    )
    db_f = _make_opencode_db(
        tmp_path / "opencode.db",
        sessions=[
            {
                "id": "oc_1",
                "directory": "C:/repo/agent-triaje-alpha",
                "time_created": "2026-10-30T12:02:00Z",
            }
        ],
        messages=[
            {
                "session_id": "oc_1",
                "time_created": "2026-10-30T12:02:05Z",
                "data": {
                    "role": "assistant",
                    "tokens": {
                        "input": 1200,
                        "cache": {"read": 150, "write": 80},
                    },
                },
            }
        ],
    )

    h_claude_before = _sha256(claude_f)
    h_codex_before = _sha256(codex_f)
    h_db_before = _sha256(db_f)

    rc = msc.main(
        [
            "--claude-jsonl",
            str(claude_f),
            "--codex-jsonl",
            str(codex_f),
            "--opencode-db",
            str(db_f),
        ]
    )
    assert rc == 0

    assert _sha256(claude_f) == h_claude_before
    assert _sha256(codex_f) == h_codex_before
    assert _sha256(db_f) == h_db_before

    status = subprocess.check_output(
        ["git", "status", "--porcelain"], text=True, encoding="utf-8"
    )
    untracked_lines = [
        line for line in status.splitlines() if not line.startswith("??")
    ]
    assert len(untracked_lines) == 0


def test_d2_fixtures_3_formatos(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D2: Parsea fixtures de los 3 formatos (claude, codex, opencode) pasados por flags."""
    claude_f = _make_claude_fixture(
        tmp_path / "c.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T10:00:00Z",
                "cwd": "/work/task-implantador-a",
                "message": {
                    "id": "c1",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_creation_input_tokens": 100,
                        "cache_read_input_tokens": 200,
                    },
                },
            }
        ],
    )
    codex_f = _make_codex_fixture(
        tmp_path / "cx.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "cx1",
                    "cwd": "/work/flight-orquestadora-1",
                    "timestamp": "2026-10-30T10:05:00Z",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 2000,
                            "cached_input_tokens": 400,
                            "cache_write_input_tokens": 150,
                        }
                    },
                },
            },
        ],
    )
    db_f = _make_opencode_db(
        tmp_path / "oc.db",
        sessions=[
            {
                "id": "oc1",
                "directory": "/work/flight-triaje-b",
                "time_created": "2026-10-30T10:10:00Z",
            }
        ],
        messages=[
            {
                "session_id": "oc1",
                "time_created": "2026-10-30T10:10:01Z",
                "data": {
                    "role": "assistant",
                    "tokens": {
                        "input": 1200,
                        "cache": {"read": 50, "write": 25},
                    },
                },
            }
        ],
    )

    rc = msc.main(
        [
            "--claude-jsonl",
            str(claude_f),
            "--codex-jsonl",
            str(codex_f),
            "--opencode-db",
            str(db_f),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "| IM |" in out
    assert "| CO |" in out
    assert "| TRclaude |" in out


def test_d3_tabla_por_rol(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D3: La tabla trae por cada rol mediana, ventana (fecha min-max) y N exactos."""
    claude1 = _make_claude_fixture(
        tmp_path / "c1.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T08:00:00Z",
                "cwd": "/work/implantador-1",
                "message": {
                    "id": "c1",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_creation_input_tokens": 50,
                        "cache_read_input_tokens": 50,
                    },
                },
            }
        ],
    )
    claude2 = _make_claude_fixture(
        tmp_path / "c2.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T12:00:00Z",
                "cwd": "/work/implantador-2",
                "message": {
                    "id": "c2",
                    "usage": {
                        "input_tokens": 3000,
                        "cache_creation_input_tokens": 50,
                        "cache_read_input_tokens": 50,
                    },
                },
            }
        ],
    )
    codex1 = _make_codex_fixture(
        tmp_path / "cx1.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "cx1",
                    "cwd": "/work/orquestadora-2",
                    "timestamp": "2026-10-30T09:00:00Z",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 5000,
                            "cached_input_tokens": 100,
                            "cache_write_input_tokens": 200,
                        }
                    },
                },
            },
        ],
    )

    rc = msc.main(
        [
            "--claude-jsonl",
            str(claude1),
            "--claude-jsonl",
            str(claude2),
            "--codex-jsonl",
            str(codex1),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Rol" in out
    assert "Mediana" in out
    assert "Ventana" in out
    assert "N" in out
    # Verificacion estricta de fila completa:
    # IM: mediana total=2100, input=2000, creation=50, read=50, ventana exact min-max, N=2
    assert (
        "| IM | 2100 | 2000 | 50 | 50 | 2026-10-30T08:00:00Z .. 2026-10-30T12:00:00Z | 2 |"
        in out
    )
    # CO: mediana total=5300, input=5000, creation=200, read=100, ventana exact min-max, N=1
    assert (
        "| CO | 5300 | 5000 | 200 | 100 | 2026-10-30T09:00:00Z .. 2026-10-30T09:00:00Z | 1 |"
        in out
    )


def test_d4_cache_separado(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D4: Columnas separadas para cache_creation (100) y cache_read (200)."""
    claude_f = _make_claude_fixture(
        tmp_path / "c_cache.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T10:00:00Z",
                "cwd": "/work/implantador-spec",
                "message": {
                    "id": "c_cache",
                    "usage": {
                        "input_tokens": 500,
                        "cache_creation_input_tokens": 100,
                        "cache_read_input_tokens": 200,
                    },
                },
            }
        ],
    )
    rc = msc.main(["--claude-jsonl", str(claude_f)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "| Cache Creation | Cache Read |" in out
    assert "| 100 | 200 |" in out


def test_d5_rol_regex(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D5: Clasificacion por regex sobre worktree (-orquestadora-\\d, -implantador-, -triaje-)."""
    f1 = _make_claude_fixture(
        tmp_path / "co.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T10:00:00Z",
                "cwd": "/repos/vuelo-orquestadora-3-alpha",
                "message": {
                    "id": "1",
                    "usage": {
                        "input_tokens": 10,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            }
        ],
    )
    f2 = _make_claude_fixture(
        tmp_path / "im.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T10:00:00Z",
                "cwd": "/repos/vuelo-implantador-1-beta",
                "message": {
                    "id": "2",
                    "usage": {
                        "input_tokens": 20,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            }
        ],
    )
    f3 = _make_claude_fixture(
        tmp_path / "tr.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T10:00:00Z",
                "cwd": "/repos/vuelo-triaje-gamma",
                "message": {
                    "id": "3",
                    "usage": {
                        "input_tokens": 30,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            }
        ],
    )
    f4 = _make_claude_fixture(
        tmp_path / "unk.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-10-30T10:00:00Z",
                "cwd": "/repos/custom-agent-folder",
                "message": {
                    "id": "4",
                    "usage": {
                        "input_tokens": 40,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            }
        ],
    )

    rc = msc.main(
        [
            "--claude-jsonl",
            str(f1),
            "--claude-jsonl",
            str(f2),
            "--claude-jsonl",
            str(f3),
            "--claude-jsonl",
            str(f4),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "| CO |" in out
    assert "| IM |" in out
    assert "| TRclaude |" in out
    assert "| DESCONOCIDO |" in out


def test_d6_warn_rc0(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D6: WARN en salida y rc=0 si sesion sin usage o linea corrupta; rc!=0 solo si unreadable."""
    corrupt_claude = tmp_path / "corrupt.jsonl"
    corrupt_claude.write_text(
        '{"type": "user", "text": "hello"}\n'
        "{bad-json-line\n"
        '{"type": "assistant", "timestamp": "2026-10-30T10:00:00Z", "cwd": "/work/implantador-1", "message": {"id": "ok", "usage": {"input_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}\n',
        encoding="utf-8",
    )
    no_usage_codex = tmp_path / "no_usage.jsonl"
    no_usage_codex.write_text(
        '{"type": "session_meta", "payload": {"id": "cx_none", "cwd": "/work/orquestadora-1", "timestamp": "2026-10-30T10:00:00Z"}}\n',
        encoding="utf-8",
    )

    rc = msc.main(
        [
            "--claude-jsonl",
            str(corrupt_claude),
            "--codex-jsonl",
            str(no_usage_codex),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "WARN" in combined

    # Fail-closed (rc=2) if totally unreadable / nonexistent file
    rc_err = msc.main(["--claude-jsonl", str(tmp_path / "nonexistent.jsonl")])
    assert rc_err == 2


def test_d7_calidad():
    """D7: Gate de calidad y presencia de modulo msc."""
    assert hasattr(msc, "main")
    assert hasattr(msc, "classify_role")
    assert hasattr(msc, "measure_startup")


def test_timestamp_tz_awareness():
    """Verifica que parse_timestamp normalice siempre a timezone UTC (evita TypeError en min/max)."""
    ts_naive = msc.parse_timestamp("2026-10-30T10:00:00")
    ts_aware = msc.parse_timestamp("2026-10-30T12:00:00Z")
    assert ts_naive.tzinfo is not None
    assert ts_aware.tzinfo is not None
    earliest = min(ts_naive, ts_aware)
    latest = max(ts_naive, ts_aware)
    assert earliest <= latest


def test_empty_tokens_triggers_warn_and_excludes_from_table(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Verifica que mensajes codex con tokens vacios emitan WARN y no cuenten en la tabla."""
    cx = _make_codex_fixture(
        tmp_path / "cx_empty.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "cx_empty",
                    "cwd": "/work/orquestadora-1",
                    "timestamp": "2026-10-30T10:00:00Z",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {}},
                },
            },
        ],
    )
    rc = msc.main(["--codex-jsonl", str(cx)])
    assert rc == 0
    captured = capsys.readouterr()
    assert "WARN" in captured.err
    # La sesion vacia no debe generar fila en la tabla para CO
    assert "| CO |" not in captured.out


def test_opencode_empty_tokens_triggers_warn_and_excludes_from_table(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Verifica que mensajes opencode con tokens={} o vacios emitan WARN y se excluyan."""
    db_f = _make_opencode_db(
        tmp_path / "oc_empty.db",
        sessions=[
            {
                "id": "oc_empty_1",
                "directory": "/work/flight-triaje-b",
                "time_created": "2026-10-30T10:10:00Z",
            }
        ],
        messages=[
            {
                "session_id": "oc_empty_1",
                "time_created": "2026-10-30T10:10:01Z",
                "data": {
                    "role": "assistant",
                    "tokens": {},
                },
            }
        ],
    )
    rc = msc.main(["--opencode-db", str(db_f)])
    assert rc == 0
    captured = capsys.readouterr()
    assert "WARN" in captured.err
    assert "| TRclaude |" not in captured.out


def _component_claude_fixture(path: Path, attachments: list[dict]) -> Path:
    records = [{"type": "attachment", "attachment": item} for item in attachments]
    records.append(
        {
            "type": "assistant",
            "cwd": "/work/implantador-componentes",
            "message": {
                "usage": {
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                }
            },
        }
    )
    return _make_claude_fixture(path, records)


def test_componente_claude_mide_categorias_y_origen(tmp_path: Path):
    """Cada categoria Claude se convierte con ceil(chars/4) y conserva su origen."""
    fixture = _component_claude_fixture(
        tmp_path / "claude-componentes.jsonl",
        [
            {"type": "prompt_snapshot", "systemPrompt": "12345"},
            {"type": "instructions", "files": [{"content": "123456"}]},
            {"type": "hook_additional_context", "content": "1234567"},
            {"type": "skill_listing", "content": "12345678"},
            {"type": "deferred_tools_delta", "addedLines": "123456789"},
            {"type": "agent_listing_delta", "addedLines": "1234"},
            {"type": "mcp_instructions_delta", "addedBlocks": "123456"},
        ],
    )
    sessions = msc.parse_claude_jsonl(fixture)
    profile = sessions[0].component_profile
    assert profile["sistema"].estimated_tokens == 2
    assert profile["instrucciones"].estimated_tokens == 2
    assert profile["memoria"].estimated_tokens == 2
    assert profile["skills"].estimated_tokens == 2
    assert profile["herramientas"].estimated_tokens == 5
    assert all(profile[name].origin for name in profile)


def test_componente_claude_ausente_es_no_medido(tmp_path: Path):
    """Una categoria ausente no se presenta como cero."""
    fixture = _component_claude_fixture(
        tmp_path / "claude-sin-memoria.jsonl",
        [{"type": "prompt_snapshot", "systemPrompt": "1234"}],
    )
    profile = msc.parse_claude_jsonl(fixture)[0].component_profile
    assert profile["sistema"].estimated_tokens == 1
    assert profile["memoria"].estimated_tokens is None
    assert profile["memoria"].measured is False


def test_componente_claude_adjuntos_se_suman(tmp_path: Path):
    """Varios adjuntos de una categoria suman caracteres antes de convertir."""
    fixture = _component_claude_fixture(
        tmp_path / "claude-dos-memorias.jsonl",
        [
            {"type": "hook_additional_context", "content": "12345"},
            {"type": "hook_additional_context", "content": "123456"},
        ],
    )
    component = msc.parse_claude_jsonl(fixture)[0].component_profile["memoria"]
    assert component.chars == 11
    assert component.estimated_tokens == 3


def test_componente_codex_y_no_medido(tmp_path: Path):
    """Codex mide sistema, instrucciones y herramientas con su frontera real."""
    fixture = _make_codex_fixture(
        tmp_path / "codex-componentes.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "cx-componentes",
                    "cwd": "/work/orquestadora-1",
                    "base_instructions": "12345",
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": "123456",
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "additional_tools", "content": "1234567"},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "assistant", "content": "ok"},
            },
            {
                "type": "token_usage_record",
                "payload": {"info": {"total_token_usage": {"input_tokens": 20}}},
            },
        ],
    )
    profile = msc.parse_codex_jsonl(fixture)[0].component_profile
    assert profile["sistema"].estimated_tokens == 2
    assert profile["instrucciones"].estimated_tokens == 2
    assert profile["herramientas"].estimated_tokens == 2
    assert profile["memoria"].estimated_tokens is None
    assert profile["skills"].estimated_tokens is None


def test_componente_opencode_no_medido_y_total_exacto(tmp_path: Path):
    """OpenCode conserva el total y declara todas las categorias no medidas."""
    db = _make_opencode_db(
        tmp_path / "opencode-componentes.db",
        [{"id": "oc-componentes", "directory": "/work/implantador-1"}],
        [{"session_id": "oc-componentes", "data": {"tokens": {"input": 37}}}],
    )
    session = msc.parse_opencode_db(str(db))[0]
    assert session.total_tokens == 37
    assert all(
        item.estimated_tokens is None for item in session.component_profile.values()
    )


def test_componente_informe_exige_origen_y_unidad(tmp_path: Path):
    """El perfil publicado debe declarar origen y unidad de estimacion."""
    fixture = _component_claude_fixture(
        tmp_path / "claude-informe.jsonl",
        [{"type": "prompt_snapshot", "systemPrompt": "1234"}],
    )
    out = msc.measure_startup([str(fixture)])[1]
    assert "Perfil de lanzamiento por rol" in out
    assert "Origen" in out
    assert "ceil(chars/4)" in out


def test_total_tokens_conserva_total_y_cota(tmp_path: Path):
    """La suma atribuida mas resto conserva el total exacto."""
    fixture = _component_claude_fixture(
        tmp_path / "claude-total.jsonl",
        [{"type": "prompt_snapshot", "systemPrompt": "12345"}],
    )
    session = msc.parse_claude_jsonl(fixture)[0]
    assert session.attributed_tokens + session.remainder == session.total_tokens
    assert session.remainder <= session.total_tokens


def test_total_tokens_atribucion_vacia_deja_todo_en_resto(tmp_path: Path):
    """Sin componentes medidos, el resto es el total y no cero artificial."""
    fixture = _component_claude_fixture(tmp_path / "claude-vacio.jsonl", [])
    session = msc.parse_claude_jsonl(fixture)[0]
    assert session.attributed_tokens == 0
    assert session.remainder == session.total_tokens


def test_total_tokens_resto_negativo_visible():
    """Una atribucion sobredimensionada conserva el resto negativo visible."""
    session = msc.SessionStartup(
        session_id="negative",
        role="IM",
        directory="/work/implantador-1",
        timestamp=msc.parse_timestamp("2026-10-30T10:00:00Z"),
        input_tokens=1,
        cache_creation=0,
        cache_read=0,
        component_profile={
            "sistema": msc.ComponentMeasurement(
                chars=8, origin="synthetic", measured=True
            )
        },
    )
    assert session.remainder < 0
    assert "NEGATIVO" in msc.format_component_profile([session])


def test_total_tokens_cota_perfil_positiva_visible_sin_violacion(tmp_path: Path):
    """Una sesion medida atribuye una fraccion positiva y no viola la cota."""
    fixture = _component_claude_fixture(
        tmp_path / "claude-cota-positiva.jsonl",
        [
            {"type": "prompt_snapshot", "systemPrompt": "1" * 40},
            {"type": "instructions", "files": ["1" * 40]},
            {"type": "hook_additional_context", "content": "1" * 40},
            {"type": "skill_listing", "content": "1" * 40},
            {"type": "deferred_tools_delta", "addedLines": "1" * 40},
        ],
    )
    session = msc.parse_claude_jsonl(fixture)[0]
    report = msc.format_component_profile([session])
    assert session.remainder < session.total_tokens
    assert "COTA_VIOLADA" not in report


def test_total_tokens_cota_perfil_pierde_cuatro_de_cinco(tmp_path: Path):
    """Perder cuatro categorias cae aunque quede una atribucion positiva."""
    fixture = _component_claude_fixture(
        tmp_path / "claude-cota-mutante.jsonl",
        [{"type": "prompt_snapshot", "systemPrompt": "1" * 40}],
    )
    session = msc.parse_claude_jsonl(fixture)[0]
    report = msc.format_component_profile([session])
    assert session.attributed_tokens > 0
    assert "COTA_VIOLADA" in report


def test_total_tokens_cota_perfil_todo_en_resto_marca_violacion():
    """Una categoria medida con cero caracteres deja visible la violacion."""
    session = msc.SessionStartup(
        session_id="zero-measured",
        role="IM",
        directory="/work/implantador-1",
        timestamp=msc.parse_timestamp("2026-10-30T10:00:00Z"),
        input_tokens=100,
        cache_creation=0,
        cache_read=0,
        component_profile={
            "sistema": msc.ComponentMeasurement(
                chars=0, origin="synthetic", measured=True
            )
        },
    )
    report = msc.format_component_profile([session])
    assert session.attributed_tokens == 0
    assert "COTA_VIOLADA" in report


def test_total_tokens_resto_usa_poblacion_medida_y_separa_sin_perfil():
    """El resto excluye sesiones sin categorias y las cuenta en sin perfil."""
    measured = msc.SessionStartup(
        session_id="measured",
        role="IM",
        directory="/work/implantador-1",
        timestamp=msc.parse_timestamp("2026-10-30T10:00:00Z"),
        input_tokens=100,
        cache_creation=0,
        cache_read=0,
        component_profile={
            "sistema": msc.ComponentMeasurement(
                chars=4, origin="synthetic", measured=True
            )
        },
    )
    unmeasured = msc.SessionStartup(
        session_id="unmeasured",
        role="IM",
        directory="/work/implantador-1",
        timestamp=msc.parse_timestamp("2026-10-30T10:00:00Z"),
        input_tokens=1800,
        cache_creation=0,
        cache_read=0,
        component_profile=msc._empty_component_profile("synthetic"),
    )
    report = msc.format_component_profile([measured, unmeasured])
    assert "Estadistico: suma sobre la poblacion medida" in report
    assert "| IM | resto | 99 (" in report
    assert "| IM | sin perfil | 1 |" in report


# Aliases according to S6 matrix
test_m1_solo_lectura = test_d1_solo_lectura
test_m2_tres_formatos = test_d2_fixtures_3_formatos
test_m3_tabla_por_rol = test_d3_tabla_por_rol
test_m4_cache_separado = test_d4_cache_separado
test_m5_rol_regex = test_d5_rol_regex
test_m6_warn_rc0 = test_d6_warn_rc0
test_m7_calidad = test_d7_calidad


# --- WOT-2026-259c: dimensiones declaradas -----------------------------------


def _session_259c(
    tmp_path: Path,
    session_id: str,
    cwd: str,
    input_tokens: int,
    model: str = "claude-opus-5-6",
) -> Path:
    """Before: recibe la identidad, el worktree y el uso de una sesion Claude.

    During: escribe el primer assistant con la forma real (sessionId y cwd).

    After: devuelve el transcript creado.
    """
    return _make_claude_fixture(
        tmp_path / f"{session_id}.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": "2026-12-09T10:00:00Z",
                "cwd": cwd,
                "sessionId": session_id,
                "message": {
                    "id": f"msg-{session_id}",
                    "model": model,
                    "usage": {
                        "input_tokens": input_tokens,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            }
        ],
    )


def _manifest_259c(path: Path, entregas: list[dict]) -> Path:
    """Before: recibe las entregas declaradas.

    During: las escribe como manifiesto JSON.

    After: devuelve la ruta del manifiesto.
    """
    path.write_text(json.dumps({"entregas": entregas}), encoding="utf-8")
    return path


def _report_259c(capsys: pytest.CaptureFixture, argv: list[str]) -> str:
    """Before: recibe los argumentos de una ejecucion que debe salir bien.

    During: ejecuta la CLI y fija la unica linea que depende del reloj.

    After: devuelve el informe emitido.
    """
    capsys.readouterr()
    assert msc.main(argv) == 0
    lines = capsys.readouterr().out.split("\n")
    return "\n".join(
        "Fecha: -" if line.startswith("Fecha: ") else line for line in lines
    )


def _rows_259c(report: str, title: str) -> list[str]:
    """Before: recibe un informe y el titulo de una seccion de reparto.

    During: toma las lineas de tabla hasta la siguiente seccion.

    After: devuelve solo las filas de datos.
    """
    section = report.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]
    return [line for line in section.splitlines() if line.startswith("| ")][1:]


_WINDOW_259C = "2026-12-09T10:00:00Z .. 2026-12-09T10:00:00Z"


def _legacy_report_259c() -> str:
    """Before: una unica sesion Claude IM de 100 tokens y HEAD "cabeza".

    During: compone el texto que emitia el medidor antes del ticket.

    After: devuelve ese texto con la fecha fijada.
    """
    components = "".join(
        f"| IM | {name} | NO MEDIDO | 0 | 1 | Claude attachment no medido |\n"
        for name in ("sistema", "instrucciones", "memoria", "skills", "herramientas")
    )
    return (
        "# Medicion de contexto de arranque por rol (WOT-2026-192b)\n"
        "Fecha: -\n"
        "HEAD: cabeza\n"
        "\n"
        "| Rol | Mediana | Input | Cache Creation | Cache Read | Ventana | N |\n"
        "|---|---|---|---|---|---|---|\n"
        f"| IM | 100 | 100 | 0 | 0 | {_WINDOW_259C} | 1 |\n"
        "## Perfil de lanzamiento por rol\n"
        "Unidad: total_tokens; estimacion de categorias: ceil(chars/4).\n"
        "Estadistico: suma sobre la poblacion medida.\n"
        'Las categorias "instrucciones" y "memoria" siguen la frontera del registro '
        "(puede haber memoria dentro de instrucciones o de mensajes developer).\n"
        "\n"
        "| Rol | Categoria | Tokens estimados | Sesiones medidas | "
        "Sesiones NO MEDIDO | Origen |\n"
        "|---|---|---:|---:|---:|---|\n"
        f"{components}"
        "| IM | resto | 0 | 0 | - | total exacto - suma estimada |\n"
        "| IM | sin perfil | 1 | - | - | total exacto excluido del resto |\n"
        "\n"
        "Cota declarada del resto: por sesion es total_tokens - suma de categorias "
        "medidas; puede ser negativo y se conserva visible.\n"
    )


def test_259c_d01_sin_opciones_el_informe_es_el_de_siempre(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """D01: sin opciones nuevas el texto completo es el anterior al ticket."""
    monkeypatch.setattr(msc, "get_current_head", lambda: "cabeza")
    transcript = _session_259c(tmp_path, "s1", "/work/implantador-1", 100)

    report = _report_259c(capsys, ["--claude-jsonl", str(transcript)])

    assert report == _legacy_report_259c()


def test_259c_d02_reparto_por_rol_intacto_con_dimensiones_nuevas(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D02: IM, TR y CO siguen como tres filas, con o sin las opciones nuevas."""
    argv: list[str] = []
    for session_id, cwd, tokens in (
        ("s-im", "/work/implantador-1", 100),
        ("s-tr", "/work/triaje-a", 200),
        ("s-co", "/work/orquestadora-2", 300),
    ):
        argv += [
            "--claude-jsonl",
            str(_session_259c(tmp_path, session_id, cwd, tokens)),
        ]
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [{"id": "E1", "estado": "cerrada", "sesiones": [{"id": "s-im", "fase": "A"}]}],
    )

    legacy = _report_259c(capsys, argv)
    extended = _report_259c(
        capsys, [*argv, "--entregas", str(manifest), "--por-backend"]
    )

    role_table = legacy.split("## Perfil")[0]
    assert [line for line in role_table.splitlines() if line.startswith("| ")][1:] == [
        f"| CO | 300 | 300 | 0 | 0 | {_WINDOW_259C} | 1 |",
        f"| IM | 100 | 100 | 0 | 0 | {_WINDOW_259C} | 1 |",
        f"| TRclaude | 200 | 200 | 0 | 0 | {_WINDOW_259C} | 1 |",
    ]
    assert extended.startswith(legacy)


def test_259c_d03_filtra_por_el_worktree_declarado(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D03: solo el worktree declarado; un hermano con el mismo prefijo no entra."""
    inside = _session_259c(tmp_path, "s1", "C:\\Work\\wt\\implantador-1", 100)
    sibling = _session_259c(tmp_path, "s2", "C:\\Work\\wt\\implantador-10", 900)
    other = _make_codex_fixture(
        tmp_path / "cx.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "cx1",
                    "cwd": "C:\\Work\\wt\\orquestadora-2",
                    "timestamp": "2026-12-09T10:00:00Z",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 5000}},
                },
            },
        ],
    )

    report = _report_259c(
        capsys,
        [
            "--claude-jsonl",
            str(inside),
            "--claude-jsonl",
            str(sibling),
            "--codex-jsonl",
            str(other),
            "--worktree",
            "c:/work/wt/implantador-1/",
        ],
    )

    role_table = report.split("## Perfil")[0]
    assert [line for line in role_table.splitlines() if line.startswith("| ")][1:] == [
        f"| IM | 100 | 100 | 0 | 0 | {_WINDOW_259C} | 1 |"
    ]
    assert "| CO |" not in report


def test_259c_d04_agrupa_por_entrega_cerrada_declarada(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D04: dos entregas cerradas con fila propia; la abierta queda fuera."""
    argv: list[str] = []
    for session_id, tokens in (("s1", 100), ("s2", 300), ("s3", 500)):
        transcript = _session_259c(tmp_path, session_id, "/work/implantador-1", tokens)
        argv += ["--claude-jsonl", str(transcript)]
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [
            {"id": "E-1", "estado": "cerrada", "sesiones": [{"id": "s1"}]},
            {"id": "E-2", "estado": "cerrada", "sesiones": [{"id": "s2"}]},
            {"id": "E-3", "estado": "abierta", "sesiones": [{"id": "s3"}]},
        ],
    )

    report = _report_259c(capsys, [*argv, "--entregas", str(manifest)])

    assert _rows_259c(report, "Reparto por entrega cerrada") == [
        f"| E-1 | 100 | 100 | 0 | 0 | {_WINDOW_259C} | 1 |",
        f"| E-2 | 300 | 300 | 0 | 0 | {_WINDOW_259C} | 1 |",
    ]
    ambiguous = _manifest_259c(
        tmp_path / "ambiguo.json",
        [
            {"id": "E-1", "estado": "cerrada", "sesiones": [{"id": "s1"}]},
            {"id": "E-2", "estado": "cerrada", "sesiones": [{"id": "s1"}]},
        ],
    )
    with pytest.raises(ValueError, match="dos veces"):
        msc.load_deliveries(ambiguous)


def test_259c_d05_las_fases_del_im_son_una_dimension(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D05: cada fase declarada es un grupo; una fase ajena al vocabulario falla."""
    argv: list[str] = []
    for session_id, tokens in (("s1", 100), ("s2", 300), ("s3", 500)):
        transcript = _session_259c(tmp_path, session_id, "/work/implantador-1", tokens)
        argv += ["--claude-jsonl", str(transcript)]
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [
            {
                "id": "E-1",
                "estado": "abierta",
                "sesiones": [
                    {"id": "s1", "fase": "B"},
                    {"id": "s2", "fase": "D"},
                    {"id": "s3"},
                ],
            }
        ],
    )

    report = _report_259c(capsys, [*argv, "--entregas", str(manifest)])

    assert _rows_259c(report, "Reparto por fase del IM") == [
        f"| B | 100 | 100 | 0 | 0 | {_WINDOW_259C} | 1 |",
        f"| D | 300 | 300 | 0 | 0 | {_WINDOW_259C} | 1 |",
    ]
    unknown = _manifest_259c(
        tmp_path / "fase-ajena.json",
        [{"id": "E-1", "estado": "cerrada", "sesiones": [{"id": "s1", "fase": "Z"}]}],
    )
    with pytest.raises(ValueError, match="fase del IM invalida"):
        msc.load_deliveries(unknown)


def test_259c_d06_nan_y_codex_separados(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D06: dos backends, cada uno con su consumo."""
    codex_argv: list[str] = []
    for name, context in (
        ("cx-con-modelo", [{"type": "turn_context", "payload": {"model": "gpt-5.6"}}]),
        ("cx-sin-modelo", []),
    ):
        rollout = _make_codex_fixture(
            tmp_path / f"{name}.jsonl",
            [
                {
                    "type": "session_meta",
                    "payload": {
                        "id": name,
                        "cwd": "/work/orquestadora-1",
                        "timestamp": "2026-12-09T10:00:00Z",
                        "model_provider": "openai",
                    },
                },
                *context,
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"last_token_usage": {"input_tokens": 700}},
                    },
                },
            ],
        )
        codex_argv += ["--codex-jsonl", str(rollout)]
    database = _make_opencode_db(
        tmp_path / "oc.db",
        [
            {
                "id": "oc1",
                "directory": "/work/implantador-1",
                "time_created": "2026-12-09T10:00:00Z",
            }
        ],
        [
            {
                "session_id": "oc1",
                "time_created": "2026-12-09T10:00:00Z",
                "data": {
                    "role": "assistant",
                    "providerID": "nan",
                    "modelID": "qwen4-35b-a3b",
                    "tokens": {"input": 100},
                },
            }
        ],
    )

    report = _report_259c(
        capsys, [*codex_argv, "--opencode-db", str(database), "--por-backend"]
    )

    assert _rows_259c(report, "Reparto por backend") == [
        f"| codex | 700 | 700 | 0 | 0 | {_WINDOW_259C} | 2 |",
        f"| nan | 100 | 100 | 0 | 0 | {_WINDOW_259C} | 1 |",
    ]


def test_259c_d08_entradas_intactas_y_salida_estable(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D08: dos ejecuciones iguales y ni un byte cambiado en las entradas."""
    transcript = _session_259c(tmp_path, "s1", "/work/implantador-1", 100)
    manifest = _manifest_259c(
        tmp_path / "entregas.json",
        [{"id": "E-1", "estado": "cerrada", "sesiones": [{"id": "s1", "fase": "A"}]}],
    )
    before = (_sha256(transcript), _sha256(manifest))
    argv = [
        "--claude-jsonl",
        str(transcript),
        "--entregas",
        str(manifest),
        "--worktree",
        "/work/implantador-1",
        "--por-backend",
    ]

    first = _report_259c(capsys, argv)
    second = _report_259c(capsys, argv)

    assert first == second
    assert (_sha256(transcript), _sha256(manifest)) == before


def test_259c_d09_rc0_valido_y_rc2_invalido(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D09: una entrada valida sale con 0 y cada declaracion invalida con 2."""
    transcript = _session_259c(tmp_path, "s1", "/work/implantador-1", 100)
    source = ["--claude-jsonl", str(transcript)]
    valid = _manifest_259c(tmp_path / "ok.json", [])
    broken = tmp_path / "roto.json"
    broken.write_text("{", encoding="utf-8")
    state = _manifest_259c(
        tmp_path / "estado.json",
        [{"id": "E-1", "estado": "pendiente", "sesiones": []}],
    )

    assert msc.main([*source, "--entregas", str(valid)]) == 0
    for extra in (
        ["--entregas", str(broken)],
        ["--entregas", str(state)],
        ["--entregas", str(tmp_path / "no-existe.json")],
        ["--worktree", "relativo/implantador-1"],
    ):
        capsys.readouterr()
        assert msc.main([*source, *extra]) == 2, extra
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith("ERROR: ")


def _shape_259c(shape_hash: str, shape: dict) -> dict:
    """Before: recibe el hash y el contenido de una forma de peticion.

    During: compone el registro api-request-shape con su forma real.

    After: devuelve el registro.
    """
    return {
        "type": "api-request-shape",
        "sessionId": "s1",
        "shapeHash": shape_hash,
        "timestamp": "2026-01-01T10:00:00.000Z",
        "version": "2.1.0",
        "shape": shape,
    }


def _request_259c(
    shape_hash: str | None, stamp: str = "2026-01-01T10:00:01.000Z"
) -> dict:
    """Before: recibe el hash declarado (o ninguno) y la marca de tiempo.

    During: compone el registro api-request con su forma real.

    After: devuelve el registro.
    """
    record = {
        "type": "api-request",
        "sessionId": "s1",
        "id": "r1",
        "timestamp": stamp,
        "querySource": "sdk",
    }
    if shape_hash is not None:
        record["shapeHash"] = shape_hash
    return record


def _answer_259c(session_id: str, cwd: str = "/work/implantador-1") -> dict:
    """Before: recibe la sesion y su worktree.

    During: compone la primera respuesta con usage.

    After: devuelve el registro assistant.
    """
    return {
        "type": "assistant",
        "sessionId": session_id,
        "cwd": cwd,
        "timestamp": "2026-12-09T10:00:00Z",
        "message": {
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 20,
                "cache_read_input_tokens": 30,
            }
        },
    }


def _table_259c(report: str, header: str) -> list[str]:
    """Before: recibe un informe y la cabecera de una tabla.

    During: salta el separador y toma las filas contiguas.

    After: devuelve las filas de datos.
    """
    rows: list[str] = []
    for line in report.split(f"{header}\n", 1)[1].split("\n")[1:]:
        if not line.startswith("| "):
            break
        rows.append(line)
    return rows


_SUMMARY_259C = "| Rol | Sesiones medidas | Sesiones NO MEDIDO |"
_DETAIL_259C = "| Rol | Herramienta | Caracteres | Sesiones |"
_PRESENCE_259C = "| Rol | Declarada | Presente | Ausente | NO MEDIDO |"
_SECTION_259C = "## Arranque por herramienta"


def test_259c_d11_caracteres_por_herramienta_de_la_forma_pedida(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """D11: fixtures (a) a (e) de la enmienda."""
    monkeypatch.setattr(msc, "get_current_head", lambda: "cabeza")
    read_first = {
        "name": "Read",
        "description": "uno",
        "input_schema": {"type": "object"},
        "eager_input_streaming": True,
    }
    read_again = {"name": "Read", "description": "dos"}
    server = {"name": "servidor", "type": "t", "model": "m", "defer_loading": True}
    accented = {
        "name": "mcp__srv__op",
        "description": "señal",
        "input_schema": {},
        "defer_loading": True,
    }
    first_shape = _shape_259c(
        "h1", {"tools": [{"name": "Vieja", "description": "x", "input_schema": {}}]}
    )
    second_shape = _shape_259c(
        "h2",
        {
            "system": [{"type": "text", "text": "x"}],
            "tools": [
                read_first,
                read_again,
                server,
                accented,
                {"type": "sin_nombre", "description": "x"},
            ],
        },
    )
    attachment = {
        "type": "attachment",
        "attachment": {"type": "deferred_tools_delta", "addedLines": "abcdefgh"},
    }
    requests = [
        _request_259c("h1", "2026-01-01T10:00:09.000Z"),
        _request_259c("h2", "2026-01-01T10:00:01.000Z"),
    ]
    with_shapes = _make_claude_fixture(
        tmp_path / "a.jsonl",
        [attachment, first_shape, second_shape, *requests, _answer_259c("sa")],
    )
    without_shapes = _make_claude_fixture(
        tmp_path / "a-sin.jsonl", [attachment, *requests, _answer_259c("sa")]
    )

    def chars(*definitions: dict) -> int:
        return sum(len(json.dumps(item, ensure_ascii=False)) for item in definitions)

    report = _report_259c(capsys, ["--claude-jsonl", str(with_shapes)])
    base = _report_259c(capsys, ["--claude-jsonl", str(without_shapes)])

    assert _table_259c(report, _SUMMARY_259C) == ["| IM | 1 | 0 |"]
    assert _table_259c(report, _DETAIL_259C) == [
        f"| IM | Read | {chars(read_first, read_again)} | 1 |",
        f"| IM | mcp__srv__op | {chars(accented)} | 1 |",
        f"| IM | servidor | {chars(server)} | 1 |",
    ]
    assert _SECTION_259C not in base
    assert report.startswith(base)
    assert (
        msc.parse_claude_jsonl(with_shapes)[0].component_profile
        == msc.parse_claude_jsonl(without_shapes)[0].component_profile
    )

    unmeasured_cases = {
        "b": [second_shape],
        "c": [second_shape, _request_259c(None)],
        "d": [
            _shape_259c("h2", {"system": [{"type": "text", "text": "x"}]}),
            _request_259c("h2"),
        ],
    }
    paths = {}
    for name, records in unmeasured_cases.items():
        cwd = "/work/otro" if name == "b" else "/work/implantador-1"
        paths[name] = _make_claude_fixture(
            tmp_path / f"{name}.jsonl",
            [*records, _answer_259c(f"s{name}", cwd)],
        )
        unmeasured = _report_259c(capsys, ["--claude-jsonl", str(paths[name])])
        role = "DESCONOCIDO" if name == "b" else "IM"
        assert _table_259c(unmeasured, _SUMMARY_259C) == [f"| {role} | 0 | 1 |"], name
        assert _table_259c(unmeasured, _DETAIL_259C) == [], name

    both = _report_259c(
        capsys,
        ["--claude-jsonl", str(paths["b"]), "--claude-jsonl", str(with_shapes)],
    )
    assert _table_259c(both, _SUMMARY_259C) == [
        "| IM | 1 | 0 |",
        "| DESCONOCIDO | 0 | 1 |",
    ]

    answer = _answer_259c("se")
    answer["message"]["usage"] = {"input_tokens": 100}
    answer["timestamp"] = "2026-12-09T10:00:00Z"
    plain = _make_claude_fixture(tmp_path / "e.jsonl", [_request_259c("h2"), answer])
    assert _report_259c(capsys, ["--claude-jsonl", str(plain)]) == _legacy_report_259c()


def test_259c_d12_presencia_de_herramientas_declaradas(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D12: presente, ausente o NO MEDIDO; el * solo vale al final."""
    argv: list[str] = []
    for session_id, names in (
        ("s1", ["Read", "mcp__srv__op"]),
        ("s2", ["mcp__srv__list"]),
        ("s3", None),
    ):
        records = [_answer_259c(session_id)]
        if names is not None:
            tools = [{"name": name, "input_schema": {}} for name in names]
            records = [
                _shape_259c("h1", {"tools": tools}),
                _request_259c("h1"),
                *records,
            ]
        transcript = _make_claude_fixture(tmp_path / f"{session_id}.jsonl", records)
        argv += ["--claude-jsonl", str(transcript)]
    declared: list[str] = []
    for name in ("mcp__srv__*", "ead", "Read", "Read"):
        declared += ["--herramienta-declarada", name]

    report = _report_259c(capsys, [*argv, *declared])

    assert _table_259c(report, _PRESENCE_259C) == [
        "| IM | Read | 1 | 1 | 1 |",
        "| IM | ead | 0 | 2 | 1 |",
        "| IM | mcp__srv__* | 2 | 0 | 1 |",
    ]
    for invalid in ("mcp__*__op", "*op", "Read**", "*", ""):
        capsys.readouterr()
        assert msc.main([*argv, "--herramienta-declarada", invalid]) == 2, invalid
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "herramienta declarada invalida" in captured.err


def _make_nan_db_546(path: Path, rows: list[dict]) -> Path:
    """Before: recibe filas de session con todas las columnas del medidor NaN.

    During: crea una base SQLite aislada y escribe exclusivamente el fixture.

    After: devuelve la ruta de la base de juguete cerrada.
    """
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY, directory TEXT, title TEXT, time_created,
            model TEXT, tokens_input, tokens_cache_read, tokens_output,
            tokens_reasoning, cost
        )
        """
    )
    for row in rows:
        conn.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"],
                row.get("directory", "/work/546"),
                row.get("title", ""),
                row.get("time_created", "2026-12-20T10:00:00.123Z"),
                row.get("model", json.dumps({"id": "qwen", "providerID": "nan"})),
                row.get("tokens_input", 0),
                row.get("tokens_cache_read", 0),
                row.get("tokens_output", 0),
                row.get("tokens_reasoning", 0),
                row.get("cost", 999999),
            ),
        )
    conn.commit()
    conn.close()
    return path


def _nan_argv_546(db: Path, tariffs: Path | None = None) -> list[str]:
    """Before: recibe una base y tarifas opcionales.

    During: compone la invocacion CLI del modo NaN.

    After: devuelve argumentos reproducibles para main.
    """
    args = ["--nan-credits", "--opencode-db", str(db)]
    if tariffs is not None:
        args += ["--tarifas", str(tariffs)]
    return args


def _write_rates_546(path: Path, values: dict[str, dict[str, float]]) -> Path:
    """Before: recibe tarifas JSON validas para un fixture.

    During: las serializa en un fichero temporal.

    After: devuelve la ruta escrita.
    """
    path.write_text(json.dumps(values), encoding="utf-8")
    return path


def test_546_d02_desglose_literal_por_dia_modelo_ficha_y_sesion(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D02: tres sesiones de dos dias agregan exactamente todos los niveles."""
    db = _make_nan_db_546(
        tmp_path / "nan.db",
        [
            {
                "id": "s1",
                "title": "WOT-2026-546 comienzo",
                "time_created": "2026-12-20T23:59:59.123Z",
                "tokens_input": 10,
                "tokens_cache_read": 20,
                "tokens_output": 30,
                "tokens_reasoning": 40,
            },
            {
                "id": "s2",
                "title": "WOT-2026-546 WOT-2026-546 fin",
                "time_created": "2026-12-20T23:59:58Z",
                "tokens_input": 1,
                "tokens_cache_read": 2,
                "tokens_output": 3,
                "tokens_reasoning": 4,
            },
            {
                "id": "s3",
                "title": "WOT-2026-547",
                "time_created": "2026-12-21T00:00:00Z",
                "tokens_input": 2,
                "tokens_cache_read": 3,
                "tokens_output": 4,
                "tokens_reasoning": 5,
            },
            {"id": "zero", "tokens_input": 0},
        ],
    )
    tariffs = _write_rates_546(
        tmp_path / "rates.json",
        {"nan/qwen": {"input": 1, "cache_read": 2, "output": 3}},
    )
    assert msc.main(_nan_argv_546(db, tariffs)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["creditos_nan_total"] == pytest.approx(0.000321, rel=1e-12, abs=0)
    assert report["creditos_nan_por_dia"] == {
        "2026-12-20": pytest.approx(0.000286, rel=1e-12, abs=0),
        "2026-12-21": pytest.approx(0.000035, rel=1e-12, abs=0),
    }
    assert report["por_modelo"] == {
        "nan/qwen": pytest.approx(0.000321, rel=1e-12, abs=0)
    }
    assert report["por_ficha"] == {
        "WOT-2026-546": pytest.approx(0.000286, rel=1e-12, abs=0),
        "WOT-2026-547": pytest.approx(0.000035, rel=1e-12, abs=0),
    }
    assert [row["session_id"] for row in report["por_sesion"]] == ["s2", "s1", "s3"]
    assert report["por_sesion"][0]["tokens"] == {
        "input": 1,
        "cache_read": 2,
        "output": 7,
    }
    assert report["por_sesion"][1]["tokens"] == {
        "input": 10,
        "cache_read": 20,
        "output": 70,
    }
    assert report["cobertura_fichas"] == {
        "sesiones_con_ficha": 3,
        "sesiones_nan": 3,
        "creditos_con_ficha": pytest.approx(0.000321, rel=1e-12, abs=0),
    }
    assert sum(report["creditos_nan_por_dia"].values()) == pytest.approx(
        report["creditos_nan_total"], rel=1e-12, abs=0
    )
    assert sum(row["creditos"] for row in report["por_sesion"]) == pytest.approx(
        report["creditos_nan_total"], rel=1e-12, abs=0
    )
    assert "zero" not in [row["session_id"] for row in report["por_sesion"]]


def test_546_d03_cost_no_influye(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D03: el coste almacenado no participa en la formula."""
    db = _make_nan_db_546(
        tmp_path / "nan.db",
        [{"id": "s", "tokens_input": 10, "tokens_output": 20, "cost": 123456789}],
    )
    rates = _write_rates_546(
        tmp_path / "rates.json",
        {"nan/qwen": {"input": 2, "cache_read": 3, "output": 5}},
    )
    assert msc.main(_nan_argv_546(db, rates)) == 0
    assert json.loads(capsys.readouterr().out)["creditos_nan_total"] == 0.00012


def test_546_d04_proveedor_ajeno_no_cuenta(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D04: una sesion cohere queda fuera y no vuelve incompleta la medida."""
    db = _make_nan_db_546(
        tmp_path / "nan.db",
        [
            {"id": "nan", "tokens_input": 10},
            {
                "id": "cohere",
                "model": json.dumps({"id": "command", "providerID": "cohere"}),
                "time_created": None,
                "tokens_input": 99,
            },
        ],
    )
    rates = _write_rates_546(
        tmp_path / "rates.json",
        {"nan/qwen": {"input": 2, "cache_read": 0, "output": 0}},
    )
    assert msc.main(_nan_argv_546(db, rates)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["completo"] is True
    assert report["cobertura_fichas"]["sesiones_nan"] == 1
    assert report["faltan_tarifas"] == []
    assert report["creditos_nan_total"] == 0.00002
    assert "cohere" not in report["por_modelo"]
    assert "cohere" not in [row["session_id"] for row in report["por_sesion"]]


def test_546_d05_modelo_nan_sin_tarifa(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D05: una tarifa ausente produce null y completo false."""
    db = _make_nan_db_546(
        tmp_path / "nan.db", [{"id": "s", "model": "nan/ausente", "tokens_input": 10}]
    )
    assert (
        msc.main(_nan_argv_546(db, _write_rates_546(tmp_path / "rates.json", {}))) == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["creditos_nan_total"] is None
    assert report["completo"] is False
    assert report["por_modelo"] == {"nan/ausente": None}
    assert report["por_sesion"][0]["motivo"] == "sin_tarifa"
    db = _make_nan_db_546(
        tmp_path / "mixed.db",
        [
            {"id": "priced", "model": "nan/qwen", "tokens_input": 10},
            {"id": "missing", "model": "nan/ausente", "tokens_input": 20},
        ],
    )
    rates = _write_rates_546(
        tmp_path / "mixed-rates.json",
        {"nan/qwen": {"input": 2, "cache_read": 0, "output": 0}},
    )
    assert msc.main(_nan_argv_546(db, rates)) == 0
    mixed = json.loads(capsys.readouterr().out)
    assert mixed["creditos_nan_total"] == 0.00002
    assert mixed["completo"] is False
    assert mixed["faltan_tarifas"] == ["nan/ausente"]


def test_546_d06_ficha_unica_y_id_largo(tmp_path: Path, capsys: pytest.CaptureFixture):
    """D06: repeticion igual vale una ficha y un identificador largo no se recorta."""
    db = _make_nan_db_546(
        tmp_path / "nan.db",
        [
            {"id": "none", "title": "sin ficha", "tokens_input": 1},
            {"id": "two", "title": "WOT-2026-546 y WOT-2026-547", "tokens_input": 1},
            {"id": "same", "title": "WOT-2026-546 / WOT-2026-546", "tokens_input": 1},
            {"id": "long", "title": "WOT-2026-5467", "tokens_input": 1},
        ],
    )
    rates = _write_rates_546(
        tmp_path / "rates.json",
        {"nan/qwen": {"input": 1, "cache_read": 0, "output": 0}},
    )
    assert msc.main(_nan_argv_546(db, rates)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["por_ficha"] == {"SIN_FICHA": 0.000003, "WOT-2026-546": 0.000001}
    assert report["cobertura_fichas"] == {
        "sesiones_con_ficha": 1,
        "sesiones_nan": 4,
        "creditos_con_ficha": 0.000001,
    }


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        pytest.param(
            "WOT-2026-101 LENTE_WOT-2026-102_r1",
            "SIN_FICHA",
            id="two-ids-with-underscore",
        ),
        pytest.param("LENTE_WOT-2026-546_r1", "WOT-2026-546", id="underscore-prefix"),
        pytest.param("WOT-2026-546R1", "WOT-2026-546", id="uppercase-suffix"),
        pytest.param("WOT-2026-546abc", "SIN_FICHA", id="lowercase-long-id"),
        pytest.param("WOT-2026-5467", "SIN_FICHA", id="numeric-long-id"),
        pytest.param(
            "WOT-2026-546a/WOT-2026-546a",
            "WOT-2026-546a",
            id="repeated-same-id",
        ),
    ],
)
def test_546_d06_id_junto_a_otros_caracteres(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    title: str,
    expected: str,
):
    """D06: los limites de ficha no dependen de ``\\b`` ni recortan ids largos."""
    db = _make_nan_db_546(
        tmp_path / "ficha.db",
        [{"id": "s", "title": title, "tokens_input": 1}],
    )
    rates = _write_rates_546(
        tmp_path / "ficha-rates.json",
        {"nan/qwen": {"input": 1, "cache_read": 0, "output": 0}},
    )
    assert msc.main(_nan_argv_546(db, rates)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["por_sesion"][0]["ficha"] == expected


def test_546_d07_tarifas_por_defecto_coinciden_con_detector(
    monkeypatch: pytest.MonkeyPatch,
):
    """D07: las tarifas declaradas en agents.json siguen la tabla del detector."""
    from scripts.flight import flight_stall_check as fsc

    monkeypatch.delenv(fsc.NAN_AGENTS_ENV, raising=False)

    expected, _ = fsc._nan_pricing_table()
    ours = msc._nan_default_rates()
    config = json.loads(msc.DEFAULT_NAN_AGENTS_PATH.read_text(encoding="utf-8"))
    registry = config["ensemble_registry"]
    free = {
        model
        for model in registry["presupuesto_nan"]["modelos_gratuitos_declarados"]
        if model.startswith("nan/")
    }
    priced = {
        backend["model"]
        for key, backend in registry["backend_keys"].items()
        if isinstance(backend, dict)
        and isinstance(backend.get("model"), str)
        and backend["model"].startswith("nan/")
        and isinstance(registry["precios"].get(key), dict)
        and "precio_por_m_creditos" in registry["precios"][key]
        and backend["model"] not in free
    }
    assert priced
    assert free
    assert set(ours) == priced | free
    assert all(ours[model] == expected[model] for model in priced)
    assert all(ours[model] == (0.0, 0.0, 0.0) for model in free)


def test_546_d08_tarifas_sustituyen_registro(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """D08: una tabla explicita no se mezcla con la tabla del registro."""
    db = _make_nan_db_546(
        tmp_path / "nan.db",
        [{"id": "s", "model": "nan/deepseek-v4-flash", "tokens_input": 10}],
    )
    rates = _write_rates_546(
        tmp_path / "rates.json",
        {"nan/otro": {"input": 1, "cache_read": 1, "output": 1}},
    )
    assert msc.main(_nan_argv_546(db, rates)) == 0
    assert (
        json.loads(capsys.readouterr().out)["por_sesion"][0]["motivo"] == "sin_tarifa"
    )


def test_546_d09_conexion_sqlite_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """D09: toda conexion del medidor lleva mode=ro y uri=True."""
    db = _make_nan_db_546(tmp_path / "nan.db", [{"id": "s", "tokens_input": 1}])
    real_connect = msc.sqlite3.connect
    calls: list[tuple[tuple, dict]] = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(msc.sqlite3, "connect", spy)
    assert msc.main(_nan_argv_546(db)) == 0
    capsys.readouterr()
    assert calls
    assert all(
        "mode=ro" in str(args[0]) and kwargs.get("uri") is True
        for args, kwargs in calls
    )


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("no-db", id="no-db"),
        pytest.param("missing-db", id="missing-db"),
        pytest.param("missing-columns", id="missing-columns"),
        pytest.param("no-session-table", id="no-session-table"),
        pytest.param("not-sqlite", id="not-sqlite"),
        pytest.param("broken-rates", id="broken-rates"),
        pytest.param("negative-rate", id="negative-rate"),
        pytest.param("text-rate", id="text-rate"),
        pytest.param("bool-rate", id="bool-rate"),
        pytest.param("nan-rate", id="nan-rate"),
        pytest.param("missing-field", id="missing-field"),
        pytest.param("tariffs-without-mode", id="tariffs-without-mode"),
        pytest.param("empty-tariffs", id="empty-tariffs"),
        pytest.param("nan-with-claude", id="nan-with-claude"),
        pytest.param("nan-with-codex", id="nan-with-codex"),
        pytest.param("nan-with-deliveries", id="nan-with-deliveries"),
        pytest.param("nan-with-backend", id="nan-with-backend"),
        pytest.param("nan-with-tool", id="nan-with-tool"),
        pytest.param("relative-worktree", id="relative-worktree"),
    ],
)
def test_546_d10_entradas_invalidas_rc2_sin_salida(  # noqa: C901
    tmp_path: Path, capsys: pytest.CaptureFixture, case: str
):
    """D10: toda combinacion invalida falla antes de crear ``--output``."""
    db = _make_nan_db_546(tmp_path / "nan.db", [{"id": "s", "tokens_input": 1}])
    output = tmp_path / f"{case}.json"
    args = ["--nan-credits", "--output", str(output)]
    if case == "no-db":
        pass
    elif case == "missing-db":
        args += ["--opencode-db", str(tmp_path / "missing.db")]
    elif case == "missing-columns":
        bad = sqlite3.connect(str(tmp_path / "bad.db"))
        bad.execute("CREATE TABLE session (id TEXT)")
        bad.commit()
        bad.close()
        args += ["--opencode-db", str(tmp_path / "bad.db")]
    elif case == "no-session-table":
        bad = sqlite3.connect(str(tmp_path / "no-session.db"))
        bad.execute("CREATE TABLE other (id TEXT)")
        bad.commit()
        bad.close()
        args += ["--opencode-db", str(tmp_path / "no-session.db")]
    elif case == "not-sqlite":
        not_db = tmp_path / "not-sqlite.db"
        not_db.write_text("not sqlite", encoding="utf-8")
        args += ["--opencode-db", str(not_db)]
    elif case == "broken-rates":
        rates = tmp_path / "broken.json"
        rates.write_text("{", encoding="utf-8")
        args += ["--opencode-db", str(db), "--tarifas", str(rates)]
    elif case in {
        "negative-rate",
        "text-rate",
        "bool-rate",
        "nan-rate",
        "missing-field",
    }:
        value: object = {
            "input": 0,
            "cache_read": 0,
            "output": 0,
        }
        if case == "negative-rate":
            value = {"input": -1, "cache_read": 0, "output": 0}
        elif case == "text-rate":
            value = {"input": "1", "cache_read": 0, "output": 0}
        elif case == "bool-rate":
            value = {"input": True, "cache_read": 0, "output": 0}
        elif case == "nan-rate":
            value = {"input": float("nan"), "cache_read": 0, "output": 0}
        elif case == "missing-field":
            value = {"input": 1, "cache_read": 0}
        rates = _write_rates_546(
            tmp_path / f"rates-{case}.json",
            {"nan/qwen": value},  # type: ignore[arg-type]
        )
        args += ["--opencode-db", str(db), "--tarifas", str(rates)]
    else:
        args += ["--opencode-db", str(db)]
        if case == "tariffs-without-mode":
            args = ["--tarifas", str(tmp_path / "none.json"), "--output", str(output)]
        elif case == "empty-tariffs":
            args += ["--tarifas", ""]
        elif case == "nan-with-claude":
            args += ["--claude-jsonl", str(tmp_path / "x.jsonl")]
        elif case == "nan-with-codex":
            args += ["--codex-jsonl", str(tmp_path / "x.jsonl")]
        elif case == "nan-with-deliveries":
            args += ["--entregas", str(tmp_path / "x.json")]
        elif case == "nan-with-backend":
            args += ["--por-backend"]
        elif case == "nan-with-tool":
            args += ["--herramienta-declarada", "Read"]
        elif case == "relative-worktree":
            args += ["--worktree", "relative/worktree"]
    assert msc.main(args) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("ERROR:")
    assert not output.exists()


def test_546_extra_dedup_en_los_dos_ordenes(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Una sesion repetida en dos bases queda una vez en ambos ordenes."""
    first = _make_nan_db_546(
        tmp_path / "one.db",
        [{"id": "same", "directory": "/work/a", "tokens_input": 1}],
    )
    second = _make_nan_db_546(
        tmp_path / "two.db",
        [{"id": "same", "directory": "/work/a", "tokens_input": 9}],
    )
    rates = _write_rates_546(
        tmp_path / "rates.json",
        {"nan/qwen": {"input": 1, "cache_read": 0, "output": 0}},
    )
    base_args = [
        "--nan-credits",
        "--tarifas",
        str(rates),
    ]
    for ordered in ((first, second), (second, first)):
        assert (
            msc.main(
                [
                    *base_args,
                    "--opencode-db",
                    str(ordered[0]),
                    "--opencode-db",
                    str(ordered[1]),
                ]
            )
            == 0
        )
        report = json.loads(capsys.readouterr().out)
        assert len(report["por_sesion"]) == 1
        assert report["por_sesion"][0]["tokens"]["input"] == 9


def test_546_extra_fecha_nula_de_nan_rc2(tmp_path: Path, capsys: pytest.CaptureFixture):
    """Una fecha nula de una sesion NaN es un error fatal sin salida."""
    db = _make_nan_db_546(
        tmp_path / "null-date.db",
        [{"id": "nan", "time_created": None, "tokens_input": 1}],
    )
    output = tmp_path / "null-date-output.json"
    assert msc.main([*_nan_argv_546(db), "--output", str(output)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("ERROR:")
    assert not output.exists()


def test_546_extra_worktree_filtra(tmp_path: Path, capsys: pytest.CaptureFixture):
    """El worktree deja una sesion dentro y descarta la de fuera."""
    db = _make_nan_db_546(
        tmp_path / "worktree.db",
        [
            {"id": "inside", "directory": "/work/in", "tokens_input": 3},
            {"id": "outside", "directory": "/work/out", "tokens_input": 99},
        ],
    )
    rates = _write_rates_546(
        tmp_path / "worktree-rates.json",
        {"nan/qwen": {"input": 1, "cache_read": 0, "output": 0}},
    )
    assert (
        msc.main(
            [
                *_nan_argv_546(db, rates),
                "--worktree",
                "/work/in",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert [row["session_id"] for row in report["por_sesion"]] == ["inside"]
    assert report["creditos_nan_total"] == 0.000003


def test_546_extra_modelo_nan_sin_proveedor_y_warn_ilegible(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Un id nan sin proveedor cuenta y un modelo ilegible solo avisa."""
    db = _make_nan_db_546(
        tmp_path / "models.db",
        [
            {
                "id": "without-provider",
                "model": json.dumps({"id": "nan/x"}),
                "tokens_input": 2,
            },
            {
                "id": "broken",
                "model": "{ roto",
                "title": "WOT-2026-999",
                "tokens_input": 4,
            },
            {
                "id": "cohere",
                "model": json.dumps({"id": "command", "providerID": "cohere"}),
                "time_created": None,
                "tokens_input": 6,
            },
        ],
    )
    rates = _write_rates_546(
        tmp_path / "models-rates.json",
        {"nan/x": {"input": 1, "cache_read": 0, "output": 0}},
    )
    assert msc.main(_nan_argv_546(db, rates)) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["creditos_nan_total"] == 0.000002
    assert report["completo"] is False
    assert [row["session_id"] for row in report["por_sesion"]] == ["without-provider"]
    assert captured.err == (
        "WARN: 1 sesiones con tokens y modelo ilegible no se cuentan; completo=false\n"
    )
    assert "WOT-2026-999" not in captured.err
    cohere_db = _make_nan_db_546(
        tmp_path / "cohere-only.db",
        [
            {
                "id": "without-provider",
                "model": json.dumps({"id": "nan/x"}),
                "tokens_input": 2,
            },
            {
                "id": "cohere",
                "model": json.dumps({"id": "command", "providerID": "cohere"}),
                "time_created": None,
                "tokens_input": 6,
            },
        ],
    )
    assert msc.main(_nan_argv_546(cohere_db, rates)) == 0
    cohere_report = json.loads(capsys.readouterr().out)
    assert cohere_report["completo"] is True
    assert cohere_report["creditos_nan_total"] == 0.000002


def test_546_extra_modelo_ilegible_y_ajeno_legible(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Proveedor vacio y texto sin barra avisan; cohere ajeno no bloquea."""
    db = _make_nan_db_546(
        tmp_path / "unreadable.db",
        [
            {
                "id": "empty-provider",
                "model": json.dumps({"id": "qwen", "providerID": "   "}),
                "tokens_input": 1,
            },
            {"id": "plain-model", "model": "qwen", "tokens_input": 1},
            {
                "id": "cohere",
                "model": json.dumps({"id": "command", "providerID": "cohere"}),
                "time_created": None,
                "tokens_input": 1,
            },
        ],
    )
    assert msc.main(_nan_argv_546(db)) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["completo"] is False
    assert report["creditos_nan_total"] == 0.0
    assert report["por_sesion"] == []
    assert captured.err == (
        "WARN: 2 sesiones con tokens y modelo ilegible no se cuentan; completo=false\n"
    )

    cohere_db = _make_nan_db_546(
        tmp_path / "cohere.db",
        [
            {
                "id": "cohere",
                "model": json.dumps({"id": "command", "providerID": "cohere"}),
                "time_created": None,
                "tokens_input": 1,
            }
        ],
    )
    assert msc.main(_nan_argv_546(cohere_db)) == 0
    cohere_report = json.loads(capsys.readouterr().out)
    assert cohere_report["completo"] is True
    assert cohere_report["creditos_nan_total"] == 0.0
